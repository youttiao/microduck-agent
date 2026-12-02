# microduck-agent — the thing that runs on the duck

A small program that lives on the robot and lets the policy website manage
it: see that it is online, install a policy on it, trigger a trick, read its
health.

It runs **on the robot**. That is the whole design, and it is what makes the
rest safe:

* **The website never holds a machine credential.** It holds a token that
  reaches this robot and nothing else. There is no setup code, no Noise PSK,
  no WiFi passphrase on our servers.
* **The robot opens no new port.** The agent dials out over HTTPS and
  long-polls for work. Home networks are NAT'd; an inbound port on a robot in
  someone's house is not an option.
* **The agent is inside the trust boundary already.** It runs on the robot and
  shells out to `robotctl`, which is already there and already speaks the
  daemon's protocol. The agent never re-implements that protocol and never
  needs a credential to reach it.

```
  the duck (behind a home router)              our website
  ┌──────────────────────────────┐             ┌──────────────────┐
  │  microduck-agent             │  HTTPS      │  /api/agent/v1/* │
  │    polls for work ───────────┼────────────►│                  │
  │    runs robotctl locally      │◄────────────┤  queues commands │
  └──────────────────────────────┘  results    └──────────────────┘
```

The wire protocol is in [`docs/protocol.md`](docs/protocol.md). A run of the
real agent against a fake robot — every line of it actually happened — is in
[`docs/transcript.txt`](docs/transcript.txt).

## Install

```sh
curl -fsSL https://microduck.20231114.xyz/agent/install.sh | sh
```

Then, on the robot, with the token the website gave you:

```sh
sudo microduck-agent configure \
  --server-url https://microduck.20231114.xyz \
  --token <the-token> \
  --robot-id <the-id> \
  --robot-name "Woody"

sudo microduck-agent doctor
```

`doctor` checks everything that could stop this: python3, `robotctl`, the
config, the daemon's socket, and — importantly — whether the robot still
refuses community policies.

A dry run of the installer, which changes nothing, is in
[`docs/install-dry-run.txt`](docs/install-dry-run.txt).

## The robot's configuration

Two settings have to be right before a community policy can be installed and
driven correctly, and both live in the robot's config:

* **`policy.allow_community`** — whether the daemon will fetch a policy from a
  Hub repo outside `pollen-robotics`. It trusts only that org by default, and
  every policy we publish is somebody else's repo. Without this, the install
  fails with a message that does not say which key is wrong.

* **`policy.ground_pick_period`** — the length of one ground-pick cycle, for a
  phase policy. The daemon **discards** the manifest's copy and drives the
  phase at the robot's own value. On a stock robot that value is unset, which
  resolves to the OFFICIAL ground pick's rate — so the policy installs, the
  button works, and the duck moves at the wrong rate. Plausibly, and wrongly.

Both live in `/var/lib/robot/robotd.toml`, the **owner layer**, which is
layered over the image's `/etc/robot/robotd.toml` key by key. Upstream's own
words: *"The owner's layer over DEFAULT_PATH: only the keys somebody changed
on this robot."*

### There is no upstream way to write them from a script

* `robotctl configure` is a full-screen editor that hard-errors without a
  terminal — `robotctl/src/configure.rs`: *"configure is interactive — run it
  in a terminal"*. There is no `--set`.
* The setter that would work — `robotd_params::edit::set_key`, with the same
  validation and atomic write as the editor — has **zero callers** and is on
  no command line.
* No IPC call writes an arbitrary key. The calls that write `robotd.toml` are
  `robot.loadPolicy`, `robot.setSkill`, `robot.removeSkill` and `pad.bind`,
  and each writes one specific key.

### So the agent writes them, into the owner layer, and only these two

Every other key is refused — including the ones beside them in the same
section: `mode`, `enabled`, `gain`, the action scales. The website may
install a policy and set the period that policy was trained at. It may not
retune the robot.

When it writes, it:

* takes the **same sidecar lock** upstream's editor takes
  (`robotd.toml.lock`), because four processes share that file — `robotctl
  configure`, `robotctl policy`, `robotctl pad` and `robotd` itself;
* writes **atomically** — a temporary file in the same directory, `fsync`,
  `rename`, then `fsync` of the directory;
* edits **one line, or adds one**. It never re-serialises the file, because
  upstream's merge replaces arrays whole: a user layer that is rewritten
  rather than edited is one that can lose a skill;
* puts the key **before** any `[[policy.skill]]` block, because a bare key
  after one belongs to that skill and not to `[policy]`;
* **checks the result against the daemon's own listing**
  (`robotctl configure --list --json`), and **puts the file back** if the
  daemon did not take it;
* **checks the type** of what it wrote, the way the daemon's own loader does.
  A parse is not enough: `allow_community = "yes"` is valid TOML and an
  invalid setting.

Every upstream writer — `robotctl configure`, `policy add`, `policy load`,
`pad bind` — asks the daemon's own loader whether it would accept the file
before putting it in place, and refuses with *"refusing to write a config
robotd would reject"*. So the install is gated by the daemon's own rules; the
agent's own write of these two keys is the one that does not pass through
that gate, which is why it checks the type itself.

### The phase install, and the one reload it needs

A phase policy (class `c`) is installed at the period it was trained at, and
that period lives in a file the daemon reads once at startup and then only
when it is told to. So the install is a sequence, and the order is the point:

1. make sure `policy.allow_community` is on — it gates the *fetch*, and
   updaterd re-reads the merged layers before every fetch, so it takes effect
   at once, with no reload;
2. `robotctl policy load ground_pick <repo>` — the policy is installed, and
   the slot is written into the owner layer;
3. write the period into the owner layer;
4. ask `robotd` to re-read `[policy]` (`robot.reloadPolicies`, over its local
   socket). Without that the duck keeps the rate it had — which is the wrong
   rate, plausibly.

**The period is written after the install, not before it.** An install can
fail — the Hub is down, the repo does not exist, the policy does not load —
and a period written before a failed install is a robot left driving its own
ground pick at a rate nobody trained it for, with nothing on the duck saying
so. A failed install leaves the robot exactly as it was.

**And a phase policy is only installed at the period it was trained at.** The
daemon drives the phase at the period it is given and takes the controls back
at 70% of the cycle, so a policy trained at one rate and driven at another
does not play the way it was trained — the move comes up short, or plays
fast. When the website sends the period the policy was trained at, the agent
compares it with the one it is about to install and **refuses** if they
disagree by more than a tenth of a percent — the same tolerance the site and
the publish pipeline use, so the three cannot contradict each other about the
same policy. The field is optional, because most of the catalogue does not
say.

* The reload re-reads the **merged** layers, so the key the agent wrote into
  the owner layer takes effect there and not before. The install itself does
  not do this: `robotctl policy load` changes a *slot*, and a slot change
  uses the parameters the daemon is already holding.
* It **disturbs the duck**. Upstream treats a reload as a change that
  interrupts whatever is in motion: the robot *goes home* first — and the home
  pose is the **standing** one, so a walking duck stops and settles into a
  neutral stance rather than sitting down. A duck that is sitting is disturbed
  by nothing.
* The reload comes **after** the install, because `robotctl policy load`
  downloads from the Hub *before* it asks the daemon to apply the policy:
  reloading first would leave the robot's own ground pick running at the
  community policy's period for the whole download.

### Why a mistake here is survivable

This is the asymmetry the whole design rests on, and it is upstream's, not
ours:

* A broken **owner layer** is *set aside*. The daemon logs it, runs on the
  base config, and reports itself **degraded** — naming the file. The robot
  keeps walking. "Broken" means a syntax error or a value of the wrong type;
  a key this build does not know is pruned with a warning, not fatal. And the
  verdict is from startup — the daemon does not re-check it while it runs.
* A broken **base layer** is **fatal**. The daemon exits and systemd
  crash-loops it.

So the agent may write the one and never the other. It writes
`/var/lib/robot/robotd.toml` and never `/etc/robot/robotd.toml`.

### If you would rather it did not

```sh
sudo microduck-agent configure --no-allow-config-writes ...
```

and the agent refuses those installs with the step to do by hand instead:

```sh
sudo robotctl configure                  # [policy] allow_community = true
sudo microduck-agent config --key policy.ground_pick_period --value 13.457143
```

The second one is the same edit, without a terminal. `robotctl configure`
also works — it just needs a terminal.

## What the website can do

| op | what | when it needs arming |
|---|---|---|
| `health` | is the robot up, is it degraded | no |
| `version` | which daemon release | no |
| `policy.list` | the slots and skills it has | no |
| `policy.search` | search the Hub | no |
| `policy.check` | what it would fetch | no |
| `config.list` | what it changes from the defaults | no |
| `logs.tail` | the daemon's journal | no |
| `policy.install` | install a policy, as a skill or into its slot | no |
| `policy.remove` | remove an installed skill | no |
| `pad.bind` | bind a gamepad button | no |
| `skill.do` | **run a skill now** | **yes** |

`policy.install` may write the two keys above, and only those, and only when
a policy needs them.

Where it goes is decided by the **class**, and the class comes from the
policy's own manifest rather than from the website:

| class | what it is | where it goes |
|---|---|---|
| `a` | a one-shot | a skill, by name |
| `b` | a perpetual gait | a slot — `walk` unless the site names one |
| `c` | a phase-driven move | `ground_pick`, and nowhere else |
| `s` | the posture-flagged one | `sitstand` |

A class-`c` or class-`s` policy named a slot that is not its own is
**refused**: a phase policy put in another slot runs on a command it was
never trained against, and moves plausibly and wrongly.

Every heartbeat also carries **what the duck has installed**, read from the
robot itself — so a policy the owner installed by hand is on it too:

```json
"policies": [
  { "name": "ground_pick", "repo": "youttiao/microduck-cmu43-pick", "class": "c",
    "origin": "community",
    "path": "/var/lib/robot/policies/youttiao/microduck-cmu43-pick/v3/alpha_pick.onnx" }
]
```

The **class** comes from the slot (`ground_pick` → `c`, `sitstand` → `s`, the
other slots → `b`, a skill → `a`), and the **repo** out of the path: upstream
lays its library out as `<org>/<name>/<revision>/` precisely *"so the path in
`robotd.toml` says where a policy came from without anything having to look
it up"*. A slot that is *not* overridden is running the policy the image
shipped and is not listed — the list is everything on this duck that is not
how the duck came.

## What the website cannot do

Not under any flag, armed or not:

* **the intent channel** — `robot.move`, `robot.head`, `robot.look`,
  `robot.pose`, `robot.mouth`. Upstream's narrow route table refuses these
  and its wide one permits them; we take the narrow one.
* `drive.move` — **reserved in the protocol, not implemented and not
  enabled.** The agent refuses it like any unknown op. The shape it would
  take, and what would make it survivable, are written down in
  [`docs/protocol.md`](docs/protocol.md) so the site and the agent do not
  have to redesign anything later.
* `robot.stop`, `robot.shutdown`, `robot.setMode`, `robot.relax`
* `account.login` / `account.logout` — credential-bearing
* `net.connect` — joins a network with a passphrase
* `os.apply` / `os.switch` — reboots into another OS slot
* `update.apply` / `update.rollback` / `pin` / `resetToGolden` — changes the
  daemon release
* `system.setPairingPin`, `system.reboot`, `duck-detector update`
* **any config key other than the two above**

### Why the narrow table

**Because `robotctl` cannot drive the duck.** This is the strongest of the
reasons and it is structural rather than a matter of policy: `robotctl`'s
`robot` namespace is `init`, `enable`, `relax`, `reboot-motors`, `do`,
`mode` and `look` — and `look` points the camera at a point in the trunk
frame, which is a pose and not a channel. There is no velocity command
anywhere in it. An agent that only shells out to `robotctl` therefore
**cannot drive the duck even in principle**, whatever the site asks for.

The upstream permission tables are the second reason, and they are about
*transport* rather than about tools. Upstream has three teleoperation paths
and they do not share a table:

| path | transport | may drive? | table |
|---|---|---|---|
| `padd` | BLE gamepad | yes | — the controller is in your hand |
| `netpadd` | LAN UDP (4210) | yes | none: it is an *intent client* of `robotd` on the local unix socket |
| `mediad` | WebRTC / rendezvous | yes | `mediad/src/route.rs` — the wide one |

`btd/src/route.rs` — the BLE phone protocol **and** the wifi lane 9444 —
**refuses** the move calls; `mediad/src/route.rs` permits them. So the
browser's two obvious routes, Web Bluetooth and the wifi lane, are exactly
the two that **cannot** drive. (A browser also cannot speak Noise at all,
which upstream says outright.) The only route that works is the one this
agent already sits on: being on the robot, and talking to `robotd` on its
local socket the way `netpadd` does.

Upstream justifies the dangerous half of its BLE route table with one sentence,
repeated:

> ten metres of radio range means whoever tapped it is looking at the robot

A website does not satisfy that. The person pressing the button may be
thousands of kilometres away, and the robot may be on a table. So the split
here is not upstream's:

* **read** — answers a question, changes nothing.
* **prepare** — changes what the robot *will* do later. Installing a policy
  does not move the duck; it decides what happens the next time somebody
  presses a button.
* **actuate** — makes the robot do something *now*. This is where a 25 cm
  biped can walk off a table, so it needs a local arming window.

### The deadman is not the whole answer

If a drive path is ever built, `robotd`'s deadman (`[safety] deadman_ms`,
500 ms) stops the duck by itself when the frames stop arriving — inside the
daemon, with nothing about the agent's health required. That is what makes a
dropped link survivable.

It does **not** make an unwatched duck safe. The sentence above — *whoever
tapped it is looking at the robot* — is still unsolved by a deadman, and a
web channel does not satisfy it. A real drive path would need a local
presence requirement on the robot (the owner holding a key, or a button being
held), not only a timeout.

## Arming

Arming is local state on the robot, in a file the website cannot write:

```sh
microduck-agent arm --minutes 10     # by the owner, on the robot
microduck-agent arm --status
microduck-agent disarm
```

The website can **see** whether a duck is armed — it is in the heartbeat and
in every poll. It cannot arm one, extend one, or shorten one. There is no op
for it and there will not be one.

The window is a wall-clock deadline on disk, not a counter in memory: a robot
that loses power and comes back must not come back armed.

## No shell, ever

The website sends an `op` from a fixed table and a JSON object of typed
arguments. **Never a command line.** The agent builds the argv itself and runs
it with `shell=False`, so a value like `cmu43-walk; reboot` is one argv
element and cannot become a second command. Arguments are validated against
patterns before that, and the install class comes from the policy's own
manifest rather than from the website — a class-`c` policy goes into the
`ground_pick` slot and nowhere else, because the daemon only drives a phase
there and a phase policy put in another slot moves plausibly and wrongly.

## When things go wrong

* **The site is unreachable** — the agent backs off (1s, 2s, 4s, 8s, 16s, 30s,
  with jitter) and does nothing. There is no queued work that fires later when
  the site comes back.
* **A command fails** — it is reported as failed, with the exit code and the
  output. It is never retried by the agent: the command may have had an
  effect.
* **A command is replayed** — refused. The agent remembers the nonces it has
  run, and a command that arrives late or twice is not executed.
* **The token is revoked** — the agent stops and says why. It does not retry
  forever.
* **A config write is rejected** — the file is put back and the install is
  refused. `robotctl health` says whether the daemon took it.

Every command, refusal and failure is appended to
`/var/lib/microduck-agent/audit.log`.

## What runs on the robot

The unit runs as **`User=root` `Group=robot`** — upstream's own profile for a
daemon that has to talk to the other daemons. `robotd`, `configd` and
`updaterd` all run exactly this way.

Root is not a choice the unit could make differently:

* `robotctl policy add` probes `/etc/robot/robotd.toml.new` for writability,
  so it needs root, and class-a policies are added that way;
* fetching a policy from the Hub is `policy.fetch`, a **mutating** `updaterd`
  call, and `updaterd` gates mutating calls by `SO_PEERCRED` against
  `allow_uids`/`allow_gids` — which the shipped `updater.toml` leaves empty,
  so **only uid 0 may fetch**;
* the agent writes the owner config layer, and that file is root-owned.

The hardening is copied from upstream's `configd.service` — the narrow-root
profile — with `CapabilityBoundingSet=` empty and `ProtectSystem=strict`. The
two writable paths are the agent's own state and `/var/lib/robot`.

The board is a **Radxa Zero 3W** on **Armbian** (Debian 13 userland),
`aarch64`, systemd 257+. It has `python3` and `curl`, and no `busybox`; the
agent uses the Python standard library only and nothing else.

## Development

```sh
python3 -m pytest tests/ -q          # no robot needed
python3 tools/transcript.py           # a run against a fake robot
sh tools/run_e2e.sh                   # the real agent against the real website
python3 -m microduck_agent doctor     # on a robot
```

`tests/fixtures/fake_robotctl` is a stand-in for `robotctl` that answers from
a table, so the agent can be exercised with no robot at all.

`tools/run_e2e.sh` is the one that talks to the other half: it starts the
website's own server on a throwaway database with a self-signed certificate,
runs the **real** agent — the real HTTPS client, the real register / poll /
result / heartbeat exchange — against it, and checks that what the website
recorded is what the agent did. It writes nothing to the website's data
directory and touches nothing deployed.

There are no third-party dependencies. The agent uses only the Python standard
library, because it runs on a board nobody installs packages on.
