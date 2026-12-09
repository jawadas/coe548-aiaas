"""GPU replicas for the AIaaS platform: list, turn on and off, and scale between one and two.

The gateway (LiteLLM) load-balances requests across every replica registered
for the model and skips one that fails. This tool owns that list: it creates
GPU pods on RunPod, waits until vLLM answers, registers them with the gateway,
and removes and terminates them again.

    python gpu.py status          the replicas, whether each answers, and their load
    python gpu.py on              keep MIN_REPLICAS running, scale up to MAX_REPLICAS under load
    python gpu.py off             unregister every replica and terminate the pods this tool made
    python gpu.py standby on|off  keep a second GPU booted but unused, so scaling up takes seconds
    python gpu.py add URL         register a pod that was started by hand (no RunPod key needed)
    python gpu.py remove URL      unregister one replica
    python gpu.py run             the control loop (what the container runs)

"off" is a state, not a one-time action: while the tool is off the loop does
nothing, so a GPU that was turned off stays off. Only pods whose name starts
with POD_PREFIX are ever terminated.

A standby GPU is a booted pod that is not registered with the gateway. When
the load calls for a second replica it is registered at once instead of a new
pod being created (which takes 3 to 12 minutes), and when the load goes away
it is unregistered again but kept running. It costs a GPU-hour like any pod.

Settings come from the environment (see docker-compose.yml). Standard library only.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any

# -- settings -------------------------------------------------------------------

GATEWAY = os.environ.get("LITELLM_BASE_URL", "http://litellm:4000").rstrip("/")
MASTER_KEY = os.environ.get("LITELLM_MASTER_KEY", "")
POD_KEY = os.environ.get("VLLM_API_KEY", "")
RUNPOD_KEY = os.environ.get("RUNPOD_API_KEY", "")
RUNPOD_API = "https://api.runpod.io/v2"
MODEL = os.environ.get("PORTAL_MODEL", "gpt-oss-20b")
STATE_FILE = os.environ.get("AUTOSCALER_STATE", "/data/state.json")

POD_PREFIX = "aiaas-replica-"
IMAGE = os.environ.get("REPLICA_IMAGE", "vllm/vllm-openai:v0.34.0")
GPU_TYPES = [g.strip() for g in os.environ.get("REPLICA_GPU_TYPES", "NVIDIA GeForce RTX 4090").split(",") if g.strip()]
CLOUD = os.environ.get("REPLICA_CLOUD", "SECURE")

MIN_REPLICAS = int(os.environ.get("MIN_REPLICAS", "1"))
MAX_REPLICAS = min(int(os.environ.get("MAX_REPLICAS", "2")), 2)  # hard cap: never more than two GPUs
SCALE_UP_RUNNING = float(os.environ.get("SCALE_UP_RUNNING", "4"))  # requests in flight per replica
SCALE_UP_AFTER = int(os.environ.get("SCALE_UP_AFTER", "60"))  # seconds of sustained load
SCALE_DOWN_AFTER = int(os.environ.get("SCALE_DOWN_AFTER", "600"))  # seconds with nothing running
DEAD_AFTER = int(os.environ.get("DEAD_AFTER", "90"))  # seconds a ready replica may stay silent
BOOT_TIMEOUT = int(os.environ.get("BOOT_TIMEOUT", "1500"))  # seconds a new pod may take to load
CREATE_BACKOFF = int(os.environ.get("CREATE_BACKOFF", "300"))  # wait after RunPod has no capacity
INTERVAL = int(os.environ.get("INTERVAL", "15"))

VLLM_ARGS = (
    "--host 0.0.0.0 --port 8000 --model openai/gpt-oss-20b --served-model-name {model} "
    "--gpu-memory-utilization 0.90 --max-model-len 32768 --api-key {key}"
)
USER_AGENT = "aiaas-autoscaler/1.0"  # RunPod's proxy refuses the default Python user agent


def log(message: str) -> None:
    print(time.strftime("%Y-%m-%d %H:%M:%S"), message, flush=True)


# -- HTTP -----------------------------------------------------------------------


class HTTPError(Exception):
    def __init__(self, status: int, body: str) -> None:
        super().__init__(f"HTTP {status}: {body[:300]}")
        self.status = status
        self.body = body


def http(method: str, url: str, *, token: str = "", body: Any = None, timeout: float = 15) -> Any:
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(url, data=data, method=method)
    request.add_header("User-Agent", USER_AGENT)
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    if data is not None:
        request.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            text = response.read().decode()
    except urllib.error.HTTPError as error:
        raise HTTPError(error.code, error.read().decode(errors="replace")) from None
    return json.loads(text) if text.strip() else None


# -- the gateway's replica list ---------------------------------------------------


def registered() -> dict[str, str]:
    """Replicas the gateway routes to, as ``{api_base: model id}``."""
    data = http("GET", f"{GATEWAY}/model/info", token=MASTER_KEY)
    replicas = {}
    for entry in data.get("data") or []:
        base = (entry.get("litellm_params") or {}).get("api_base")
        if entry.get("model_name") == MODEL and base:
            replicas[base.rstrip("/")] = (entry.get("model_info") or {}).get("id")
    return replicas


def register(base: str) -> None:
    body = {
        "model_name": MODEL,
        "litellm_params": {"model": f"hosted_vllm/{MODEL}", "api_base": base, "api_key": POD_KEY},
    }
    http("POST", f"{GATEWAY}/model/new", token=MASTER_KEY, body=body)
    log(f"registered {base} with the gateway")


def unregister(base: str) -> None:
    model_id = registered().get(base.rstrip("/"))
    if model_id:
        http("POST", f"{GATEWAY}/model/delete", token=MASTER_KEY, body={"id": model_id})
        log(f"unregistered {base}")


# -- one replica's health and load -------------------------------------------------


def answers(base: str) -> bool:
    try:
        request = urllib.request.Request(base.removesuffix("/v1") + "/health", headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status == 200
    except (urllib.error.URLError, TimeoutError, OSError):
        return False


_METRIC = re.compile(r"^vllm:num_requests_(running|waiting)\{[^}]*\}\s+([0-9.eE+-]+)", re.M)


def load(base: str) -> float | None:
    """Requests running plus waiting on the replica, from vLLM's Prometheus metrics."""
    try:
        request = urllib.request.Request(base.removesuffix("/v1") + "/metrics", headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(request, timeout=5) as response:
            text = response.read().decode()
    except (urllib.error.URLError, TimeoutError, OSError):
        return None
    return sum(float(value) for _, value in _METRIC.findall(text))


# -- RunPod ---------------------------------------------------------------------


def pod_url(pod_id: str) -> str:
    return f"https://{pod_id}-8000.proxy.runpod.net/v1"


def create_pod() -> str:
    """Create a replica pod on the first GPU type that has capacity. Returns its id."""
    last = None
    for gpu in GPU_TYPES:
        body = {
            "name": f"{POD_PREFIX}{int(time.time())}",
            "image": IMAGE,
            "args": VLLM_ARGS.format(model=MODEL, key=POD_KEY),
            "ports": ["8000/http"],
            "disk": 40,
            "cloud": CLOUD,
            "gpu": {"id": gpu, "count": 1},
        }
        try:
            pod = http("POST", f"{RUNPOD_API}/pods", token=RUNPOD_KEY, body=body, timeout=60)
        except HTTPError as error:
            if error.status in (400, 403):  # no capacity for this GPU (or not allowed): try the next
                last = error
                continue
            raise
        log(f"created pod {pod['id']} ({gpu}, {pod.get('cost')}/hr)")
        return pod["id"]
    raise last or RuntimeError("no GPU types configured")


def terminate_pod(pod_id: str) -> None:
    try:
        http("DELETE", f"{RUNPOD_API}/pods/{pod_id}", token=RUNPOD_KEY, timeout=60)
    except HTTPError as error:
        if error.status != 404:
            raise
    log(f"terminated pod {pod_id}")


def own_pods() -> list[str]:
    """Ids of every pod on the account that this tool created (by name prefix)."""
    data = http("GET", f"{RUNPOD_API}/pods", token=RUNPOD_KEY, timeout=30)
    return [p["id"] for p in data.get("pods", []) if str(p.get("name", "")).startswith(POD_PREFIX)]


# -- state ------------------------------------------------------------------------


@dataclass
class Pod:
    id: str
    created: float
    ready_since: float | None = None  # when it first answered and was registered
    last_answer: float | None = None
    standby: bool = False  # booted but not registered: waiting to be promoted


@dataclass
class State:
    mode: str = "off"  # "on" or "off"
    pods: dict[str, Pod] = field(default_factory=dict)
    busy_since: float | None = None  # load above the scale-up threshold since
    idle_since: float | None = None  # nothing running anywhere since
    backoff_until: float = 0.0
    standby: bool = False  # keep one standby pod next to the serving ones

    @classmethod
    def load(cls) -> State:
        try:
            raw = json.load(open(STATE_FILE))
        except (OSError, ValueError):
            return cls()
        pods = {k: Pod(**v) for k, v in raw.pop("pods", {}).items()}
        return cls(pods=pods, **raw)

    def save(self) -> None:
        os.makedirs(os.path.dirname(STATE_FILE) or ".", exist_ok=True)
        raw = {**self.__dict__, "pods": {k: v.__dict__ for k, v in self.pods.items()}}
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w") as file:
            json.dump(raw, file, indent=2)
        os.replace(tmp, STATE_FILE)


# -- the scaling decision (pure, unit-tested) --------------------------------------


@dataclass
class Observation:
    """What one pass of the loop saw."""

    now: float
    answering: dict[str, bool]  # pod id -> answers its health check
    load: float  # requests running + waiting, summed over answering replicas


def decide(state: State, seen: Observation) -> list[tuple[str, str]]:
    """Update the timers in ``state`` and return the actions to take, as (verb, pod id) pairs.

    Verbs: ``register`` (a booting pod now answers, or a standby pod is
    promoted), ``drop`` (unregister and terminate a pod), ``create`` (start one
    more pod; the id is empty), ``create_standby`` (start a standby pod) and
    ``unregister`` (a serving pod becomes the standby again).
    """
    now, actions = seen.now, []
    if state.mode != "on":
        return [("drop", pod_id) for pod_id in state.pods]

    for pod_id, pod in state.pods.items():
        if pod.standby:
            if seen.answering.get(pod_id):
                pod.last_answer = now
            elif pod.last_answer is not None and now - pod.last_answer > DEAD_AFTER:
                actions.append(("drop", pod_id))
            elif pod.last_answer is None and now - pod.created > BOOT_TIMEOUT:
                actions.append(("drop", pod_id))
            continue
        if seen.answering.get(pod_id):
            pod.last_answer = now
            if pod.ready_since is None:
                pod.ready_since = now
                actions.append(("register", pod_id))
        elif pod.ready_since is not None and now - (pod.last_answer or pod.ready_since) > DEAD_AFTER:
            actions.append(("drop", pod_id))  # it was serving and went silent
        elif pod.ready_since is None and now - pod.created > BOOT_TIMEOUT:
            actions.append(("drop", pod_id))  # it never came up

    dropping = {pod_id for verb, pod_id in actions if verb == "drop"}
    standbys = [pid for pid, pod in state.pods.items() if pod.standby and pid not in dropping]
    if not state.standby:  # standby was turned off: let it go
        actions += [("drop", pid) for pid in standbys if ("drop", pid) not in actions]
        standbys = []
    alive = [pid for pid, pod in state.pods.items() if not pod.standby and pid not in dropping]
    ready = [pid for pid in alive if state.pods[pid].ready_since is not None]
    booting = len(alive) - len(ready)

    # Load: sustained high load per ready replica asks for one more; long idleness for one fewer.
    per_replica = seen.load / len(ready) if ready else 0.0
    state.busy_since = (state.busy_since or now) if ready and per_replica >= SCALE_UP_RUNNING else None
    state.idle_since = (state.idle_since or now) if ready and seen.load == 0 else None

    wanted = MIN_REPLICAS
    if state.busy_since is not None and now - state.busy_since >= SCALE_UP_AFTER:
        wanted = MAX_REPLICAS
    elif len(ready) > MIN_REPLICAS and not (state.idle_since and now - state.idle_since >= SCALE_DOWN_AFTER):
        wanted = len(ready)  # stay scaled up until it has been idle long enough
    wanted = max(MIN_REPLICAS, min(MAX_REPLICAS, wanted))

    warm = [pid for pid in standbys if seen.answering.get(pid)]
    if len(alive) < wanted and booting == 0:
        if warm:  # promote the standby: serving within this pass
            pod = state.pods[warm[0]]
            pod.standby, pod.ready_since, pod.last_answer = False, now, now
            actions.append(("register", pod.id))
        elif standbys:
            pass  # the standby is still booting; it is promoted as soon as it answers
        elif now >= state.backoff_until:
            actions.append(("create", ""))
    elif len(ready) > wanted and booting == 0:
        newest = max(ready, key=lambda pid: state.pods[pid].ready_since or 0)
        if state.standby and not standbys:  # keep it running as the standby
            pod = state.pods[newest]
            pod.standby, pod.ready_since = True, None
            actions.append(("unregister", newest))
        else:
            actions.append(("drop", newest))
        state.idle_since = None
    elif state.standby and not standbys and alive and len(alive) < MAX_REPLICAS and now >= state.backoff_until:
        actions.append(("create_standby", ""))
    return actions


# -- applying it ----------------------------------------------------------------


def observe(state: State) -> Observation:
    answering, total = {}, 0.0
    for pod_id, pod in state.pods.items():
        base = pod_url(pod_id)
        answering[pod_id] = answers(base)
        if answering[pod_id] and pod.ready_since is not None:
            total += load(base) or 0.0
    return Observation(time.time(), answering, total)


def apply(state: State, actions: list[tuple[str, str]]) -> None:
    for verb, pod_id in actions:
        try:
            if verb == "register":
                register(pod_url(pod_id))
            elif verb == "unregister":
                unregister(pod_url(pod_id))
            elif verb == "drop":
                unregister(pod_url(pod_id))
                terminate_pod(pod_id)
                state.pods.pop(pod_id, None)
            elif verb in ("create", "create_standby"):
                new_id = create_pod()
                state.pods[new_id] = Pod(id=new_id, created=time.time(), standby=verb == "create_standby")
        except HTTPError as error:
            if verb in ("create", "create_standby"):
                state.backoff_until = time.time() + CREATE_BACKOFF
                log(f"could not create a pod, retrying in {CREATE_BACKOFF}s: {error}")
            else:
                log(f"{verb} {pod_id} failed, will retry: {error}")
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            log(f"{verb} {pod_id} failed, will retry: {error}")


def reconcile(state: State) -> None:
    """Adopt or clean up pods this tool made but lost track of (a crash between steps)."""
    for pod_id in own_pods():
        if pod_id not in state.pods:
            log(f"found untracked pod {pod_id}")
            if state.mode == "on":
                state.pods[pod_id] = Pod(id=pod_id, created=time.time())
            else:
                terminate_pod(pod_id)


def run() -> None:
    if not (MASTER_KEY and POD_KEY):
        sys.exit("LITELLM_MASTER_KEY and VLLM_API_KEY are required")
    if not RUNPOD_KEY:
        log("RUNPOD_API_KEY is not set: automatic scaling is disabled. Use 'add' and 'remove' by hand.")
        while True:
            time.sleep(3600)
    state = State.load()
    reconcile(state)
    state.save()
    log(f"autoscaler started: mode={state.mode}, replicas {MIN_REPLICAS} to {MAX_REPLICAS}")
    while True:
        state = State.load()  # the CLI may have changed the mode
        try:
            seen = observe(state)
            actions = decide(state, seen)
            if actions:
                log(f"load {seen.load:g}, actions {actions}")
            apply(state, actions)
        except Exception as error:  # keep the loop alive whatever happens in one pass
            log(f"pass failed: {error!r}")
        state.save()
        time.sleep(INTERVAL)


# -- command line ------------------------------------------------------------------


def status() -> None:
    state = State.load()
    print(f"mode: {state.mode}   replicas: min {MIN_REPLICAS}, max {MAX_REPLICAS}   standby: {'on' if state.standby else 'off'}")
    print(f"automatic scaling: {'available' if RUNPOD_KEY else 'unavailable (no RUNPOD_API_KEY)'}")
    managed = {pod_url(pid): pid for pid in state.pods}
    bases = set(registered()) | set(managed)
    if not bases:
        print("no GPU replicas")
    for base in sorted(bases):
        pod = state.pods.get(managed.get(base, ""))
        origin = "autoscaler" if pod else "added by hand"
        stage = ("standby" if pod and pod.standby else "booting" if pod and pod.ready_since is None
                 else "registered" if base in registered() else "-")
        up = answers(base)
        running = load(base) if up else None
        print(f"{'LIVE' if up else 'DOWN'}  {base}  {origin}, {stage}, load {running if running is not None else '-'}")


def main(argv: list[str]) -> None:
    command = argv[1] if len(argv) > 1 else "status"
    if command == "run":
        run()
    elif command == "status":
        status()
    elif command in ("on", "off"):
        state = State.load()
        state.mode = command
        state.save()
        print(f"autoscaler {command}." + (" Pods it made are terminated within a minute." if command == "off" else ""))
        if command == "off":
            for base in registered():
                unregister(base)
    elif command == "standby" and len(argv) == 3 and argv[2] in ("on", "off"):
        state = State.load()
        state.standby = argv[2] == "on"
        state.save()
        print(f"standby {argv[2]}." + (" A standby GPU is created within a minute and boots in 3 to 12 minutes."
                                       if state.standby else " The standby GPU is terminated within a minute."))
    elif command == "add" and len(argv) == 3:
        register(argv[2].rstrip("/"))
    elif command == "remove" and len(argv) == 3:
        unregister(argv[2])
    else:
        print(__doc__)
        sys.exit(2)


if __name__ == "__main__":
    main(sys.argv)
