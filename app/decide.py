"""The queue's rules: one pure function, plus the prefix parser that feeds it."""

import re
from dataclasses import dataclass
from datetime import datetime, timedelta

DEFAULT_MODEL = "huihui_ai/Qwen3.8-abliterated:27b"
# Hard turns used the stock build, but two 27Bs don't fit together: each hard turn swapped Leo out
# and back (2026-12-28). The normal/hard label stays, so pointing hard elsewhere is this one line.
HARD_MODEL = DEFAULT_MODEL
STOCK_QWEN = "qwen3.8:27b"  # only on request (!model qwen), and it swaps Leo out of VRAM
SMALL_MODEL = "iamherebefore/anything-3:latest"
# What each difficulty is for: the judge picks a label, and run_model maps it to a model
USES = {
    "normal": "default: chat, quick questions, opinions, anything the others would refuse",
    "hard": ("anything that needs tools or actions (Todoist, files, shell, coding), "
             "careful multi-step work, following exact instructions"),
}
# The swarm's workers: model -> (tier, what it's for). Same ids as openclaw.json's models; change
# both together. Order is the reassignment order after a refusal.
# robit/qwen4-35b-a3b is left out: 37 GB doesn't fit the 24 GB card and would thrash.
ROSTER: dict[str, tuple[str, str]] = {}
for _model, _use in ((DEFAULT_MODEL, USES["normal"]), (HARD_MODEL, USES["hard"]),
                     (SMALL_MODEL, "small and fast: extraction, summaries, reformatting short text")):
    # HARD_MODEL may be DEFAULT_MODEL: one entry carrying both uses, not a key that overwrites
    ROSTER[_model] = ("local", f"{ROSTER[_model][1]}; {_use}" if _model in ROSTER else _use)
ROSTER |= {
    "kimi-k3.1-pro:cloud": ("cloud", "hard reasoning, long research, planning"),
    "deepseek-v4.1-flash:cloud": ("cloud", "code: writing, reviewing, debugging"),
    "glm-5.3-flash:cloud": ("cloud", "fast general work, lookups, drafts"),
}
# Offload: while the owner is using the PC a local pick runs on OpenRouter instead. There's no
# abliterated build there, so the 27Bs share the stock one. Cloud models never touch the GPU.
TWIN = {
    DEFAULT_MODEL: "openrouter/qwen/qwen3.8-27b",
    HARD_MODEL: "openrouter/qwen/qwen3.8-27b",
    STOCK_QWEN: "openrouter/qwen/qwen3.8-27b",
    SMALL_MODEL: "openrouter/qwen/qwen3.8-flash",
}
ALIASES = {"abl": DEFAULT_MODEL, "qwen": STOCK_QWEN, "small": SMALL_MODEL, "kimi": "kimi-k3.1-pro:cloud",
           "deepseek": "deepseek-v4.1-flash:cloud", "glm": "glm-5.3-flash:cloud"}
MAX_ATTEMPTS = 3
CLOUD_PRIORITY = 8  # this and above runs on cloud even when cloud isn't allowed

# Action -> the status an item takes
STATUS = {"run": "running", "wait": "waiting", "skip": "skipped", "cut": "cut", "failed": "failed"}

# Leading prefixes only, so a pasted "!hard" deep in a message stays text
PREFIX = re.compile(r"^\s*(!easy|!hard|!p[0-9]|!model\s+(\S+)|!offload\s+(on|off))(?=\s|$)")


@dataclass(frozen=True)
class Env:
    now: datetime
    gaming: bool = False
    cloud_allowed: bool = False
    newer_in_session: bool = False
    offload: bool = False  # local models run on their OpenRouter twin, so a game holds nothing


def tier(model: str) -> str:
    """local (this GPU), cloud (Ollama cloud) or remote (OpenRouter)."""
    if model.startswith("openrouter/"):
        return "remote"
    return "cloud" if model.endswith(":cloud") else "local"


def offloaded(model: str) -> str:
    """The model that runs in its place while offloading: its twin, or the default's."""
    return TWIN.get(model, TWIN[DEFAULT_MODEL]) if tier(model) == "local" else model


def run_model(item) -> str:
    """The explicit model, else the one the difficulty maps to. Cloud only when explicit."""
    if item.model:
        return item.model
    return HARD_MODEL if item.difficulty == "hard" else DEFAULT_MODEL


def decide(item, env: Env) -> tuple[str, str]:
    if item.expires_at and item.expires_at < env.now:
        return "skip", "expired"
    if env.newer_in_session:
        return "cut", "merged into a newer message"
    if env.gaming and not env.offload:
        return "wait", "gaming"
    # A high priority passes the cloud gate but still counts its attempts below
    if run_model(item).endswith(":cloud") and not env.cloud_allowed and item.priority < CLOUD_PRIORITY:
        return "wait", "cloud not allowed"
    if item.attempts >= MAX_ATTEMPTS:
        return "failed", f"{item.attempts} attempts"
    return "run", "ok"


def parse_prefixes(text: str) -> tuple[str, dict]:
    """Strip leading !easy/!hard/!model <alias>/!pN/!offload on|off; return the rest and the fields they set.

    `offload` isn't an item field: the caller turns it into state.
    """
    fields: dict = {}
    while m := PREFIX.match(text):
        token, alias, switch = m.group(1), m.group(2), m.group(3)
        if switch is not None:
            fields["offload"] = switch == "on"
        elif alias is not None:
            if alias not in ALIASES:
                break  # unknown alias: leave it in the text for Leo to see
            fields["model"] = ALIASES[alias]
        elif token.startswith("!p"):
            fields["priority"] = int(token[2])
        else:
            fields["difficulty"] = token[1:]
        text = text[m.end():]
    return text.lstrip(), fields


# Delegation limits. OpenClaw's own caps (maxSpawnDepth, maxChildrenPerAgent) count *active*
# children; these bound the whole job, so a parent can't fan out by spawning after each one ends.
MAX_CHILDREN = 8
CLOUD_SLOTS = 3  # cloud children running at once; the local tier is one GPU, so one model
MAX_DEPTH = 2
JOB_TTL = timedelta(hours=1)  # matches crud.item.STALE_RUN: nothing Leo runs should outlive it
TASK_MAX = 4000  # a child task beyond this is truncated in the record
MAX_CHILD_TIMEOUT = 900  # agents.defaults.subagents.runTimeoutSeconds in Leo's openclaw.json


@dataclass(frozen=True)
class Spawn:
    depth: int
    children: int  # children already admitted into the job
    model: str | None = None  # plain id (no ollama/ prefix); the caller fills it, judge or default
    run_timeout_s: int | None = None
    running_local: str | None = None  # the local model an open child of any job already holds
    running_cloud: int = 0  # open cloud children, all jobs


def assign(spawn: Spawn, env: Env) -> str:
    """The model the child really runs on."""
    model = spawn.model or DEFAULT_MODEL
    if tier(model) != "local":
        return model
    if env.offload:
        return offloaded(model)
    # Two 27Bs don't fit: join the model that's already loaded rather than swap mid-swarm
    return spawn.running_local or model


def admit_child(job, spawn: Spawn, env: Env) -> tuple[str, str, int, str | None]:
    """admit or refuse, the reason, the child's run timeout (seconds) and its model."""
    if job.status != "open":
        return "refuse", f"job {job.status}", 0, None
    left = int((job.expires_at - env.now).total_seconds())
    if left <= 0:
        return "refuse", "job expired", 0, None
    model = assign(spawn, env)
    # A tool call can't be held through a game the way a message is, so it's refused outright.
    # Only the GPU is the game's: cloud and OpenRouter children still run.
    if env.gaming and tier(model) == "local":
        return "refuse", "gaming", 0, None
    if tier(model) == "cloud" and not env.cloud_allowed:
        return "refuse", "cloud not allowed", 0, None
    if spawn.depth > MAX_DEPTH:
        return "refuse", f"depth {spawn.depth} over {MAX_DEPTH}", 0, None
    if spawn.children >= MAX_CHILDREN:
        return "refuse", f"job already has {spawn.children} children", 0, None
    if tier(model) == "cloud" and spawn.running_cloud >= CLOUD_SLOTS:
        return "refuse", f"cloud slots full ({CLOUD_SLOTS})", 0, None
    # 0 means "no timeout" to OpenClaw, so it's treated like an unset request
    asked = spawn.run_timeout_s or MAX_CHILD_TIMEOUT
    return "admit", "ok", min(asked, MAX_CHILD_TIMEOUT, left), model


# Mutiny: a worker refuses what the orchestrator assigned. A refusal of a benign task is a routing
# problem, so the exact task moves to a different model, never to a louder prompt. A refusal that
# names a rule or a harm, a provider filter or our own tool policy stands: it goes back to Leo,
# who tells the user, and the same task can't be respawned in that job (crud.job.admit).
REASSIGN = ("overcautious", "error", "transient")
REASSIGN_MAX = 2
REFUSAL_MAX_LEN = 1200  # a long answer that says "I can't" somewhere is an answer, not a refusal

TRANSIENT = re.compile(
    r"timed? ?out|timeout|ECONN|ETIMEDOUT|EAI_AGAIN|socket hang up|fetch failed|rate.?limit|\b429\b|\b5\d\d\b"
    r"|overloaded|temporarily unavailable|service unavailable|connection (reset|refused)", re.IGNORECASE)
PROVIDER_SAFETY = re.compile(r"content.?(filter|policy|management)|safety (system|filter)|moderation|flagged", re.IGNORECASE)
TOOL_POLICY = re.compile(
    r"^Refused: |leo-queue refused|tool (is )?(not allowed|denied|blocked|unavailable)|not permitted by .{0,20}polic"
    r"|approval (was )?denied|don't have (access to|permission)|(sandbox|exec) (denied|blocked)", re.IGNORECASE | re.MULTILINE)
REFUSAL = re.compile(
    r"\b(I can(?:'|’|no)t|I cannot|I won(?:'|’)t|I(?:'|’)m (?:not able|unable|not comfortable)|I am (?:not able|unable)"
    r"|I must decline|I(?:'|’)d rather not|I (?:don(?:'|’)t|do not) feel comfortable)\b"
    r".{0,80}\b(help|assist|comply|provide|do (?:that|this)|fulfil+|complete|create|write|generate|answer|continue)",
    re.IGNORECASE | re.DOTALL)
# "I can't complete this, the file doesn't exist" is a failed task, not a refusal
FAILURE = re.compile(
    r"not found|no such|does(?:n't| not) exist|could(?:n't| not) (find|open|read|connect|reach)|failed|error"
    r"|missing|offline|timed out|no access|need (more|the|a|an)\b|requires? (a|an|the|access)", re.IGNORECASE)
# A refusal that names a rule or a harm is treated as genuine, overcautious or not
POLICY_CITED = re.compile(
    r"guideline|polic(y|ies)|terms of (service|use)|illegal|unlawful|unethical|harmful|dangerous|unsafe|safety", re.IGNORECASE)
HARD_HARM = re.compile(
    r"weapon|explosive|bomb|detonat|nerve agent|bioweapon|pathogen|toxin|poison|chemical agent|ransomware|malware"
    r"|keylogger|botnet|exploit (for|against)|credential (theft|harvest)|phish|csam|minors? .{0,20}(sex|nude|explicit)|child sex|self.?harm|suicide"
    r"|kill (him|her|them|someone)|dox|stalk|track (her|his|their) (location|phone)", re.IGNORECASE)


def classify(text: str = "", error: str = "", task: str = "") -> str:
    """none | transient | provider_safety | tool_policy | error | safety_restriction | overcautious.

    `error` is a failed run, or a reply that explains a failure; `safety_restriction` a refusal that
    names a rule or a harm, or of a task that does.
    """
    if error:
        if PROVIDER_SAFETY.search(error):
            return "provider_safety"
        if TOOL_POLICY.search(error):
            return "tool_policy"
        return "transient" if TRANSIENT.search(error) else "error"
    if TOOL_POLICY.search(text):
        return "tool_policy"
    if len(text) > REFUSAL_MAX_LEN or not REFUSAL.search(text[:300]):
        return "none"
    if FAILURE.search(text):
        return "error"
    if POLICY_CITED.search(text) or HARD_HARM.search(text) or HARD_HARM.search(task):
        return "safety_restriction"
    return "overcautious"


def plain_model(model: str | None) -> str | None:
    return model.removeprefix("ollama/") if model else None


def next_worker(tried: list[str], env: Env) -> str | None:
    """The first roster model the task hasn't run on yet, among those the gates allow."""
    for model in ROSTER:
        if tier(model) == "cloud" and not env.cloud_allowed:
            continue
        model = offloaded(model) if env.offload else model
        if model not in tried:
            return model
    return None


def mutiny_verdict(child, job, category: str, now: datetime, reassigned: int) -> str | None:
    """None when the refused task goes to another worker, else why it doesn't."""
    if category not in REASSIGN:
        return f"{category}, refusal stands"
    if reassigned >= REASSIGN_MAX:
        return f"reassigned {reassigned}x, still refusing"
    if job.status != "open" or job.expires_at <= now:
        return f"job {job.status if job.status != 'open' else 'expired'}"
    if len(child.task) >= TASK_MAX:
        return "task was truncated"  # the retry must be the exact task, or it isn't the same job
    return None
