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
* **The agent is inside the trust boundary already.** It runs as a local user
  in the `robot` group and shells out to `robotctl`, which is already on the
  robot and already speaks the daemon's protocol over `/run/robotd.sock`. The
  agent never re-implements that protocol and never needs a credential to
  reach it.

```
  the duck (behind a home router)              our website
  ┌──────────────────────────────┐             ┌──────────────────┐
  │  microduck-agent             │  HTTPS      │  /api/agent/v1/* │
  │    polls for work ───────────┼────────────►│                  │
  │    runs robotctl locally      │◄────────────┤  queues commands │
  └──────────────────────────────┘  results    └──────────────────┘
```

The wire protocol is in [`docs/protocol.md`](docs/protocol.md).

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
config, and — importantly — whether the robot still refuses community
policies.

## The one thing you do by hand

Every policy we publish is a third-party repo, and the daemon trusts only the
`pollen-robotics` org by default. So the robot has to be told to accept ours:

```sh
sudo robotctl configure        # [policy] allow_community = true
```

**The agent does not do this for you**, and there is no flag to make it. Two
reasons, both from upstream's own source:

* `robotctl configure` is a terminal UI — `robotctl/src/configure.rs:531`
  returns `Err("configure is interactive — run it in a terminal")` when stdout
  is not a terminal. There is no `--set` and no `robotctl config set`.
* The setter that would work — `robotd-params/src/edit.rs:833`,
  `pub fn set_key(path, key, value)`, with the same validation and atomic
  write as the TUI editor — is Rust, has **zero callers**, and is on no CLI.

And the reason the agent does not hand-roll a TOML editor instead is the trap
in that file: a bad value in the **user layer** (`/var/lib/robot/robotd.toml`)
discards **the whole layer**, silently, and leaves the robot running on the
base config with a "degraded" health verdict. One wrong key throws away every
other key the owner had set. A bad value in the **base layer**
(`/etc/robot/robotd.toml`) is worse: the daemon exits and systemd crash-loops
it. So the agent checks, and tells you the step, rather than writing a config
file that a robot would reject.

The agent **never** writes either file.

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

## What the website cannot do

Not under any flag, armed or not:

* **continuous teleop** — `robot.move`, `robot.head`, `robot.look`,
  `robot.pose`, `robot.mouth`. Upstream's BLE route table refuses these and
  its WebRTC table permits them; we take the narrow one.
* `robot.stop`, `robot.shutdown`, `robot.setMode`, `robot.relax`
* `account.login` / `account.logout` — credential-bearing
* `net.connect` — joins a network with a passphrase
* `os.apply` / `os.switch` — reboots into another OS slot
* `update.apply` / `update.rollback` / `pin` / `resetToGolden` — changes the
  daemon release
* `system.setPairingPin`, `system.reboot`, `duck-detector update`

### Why the narrow table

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

Every command, refusal and failure is appended to
`/var/lib/microduck-agent/audit.log`.

## Development

```sh
python3 -m pytest tests/ -q          # no robot needed
python3 -m microduck_agent doctor     # on a robot
```

`tests/fixtures/fake_robotctl` is a stand-in for `robotctl` that answers from
a table, so the agent can be exercised with no robot at all.

There are no third-party dependencies. The agent uses only the Python standard
library, because it runs on a board nobody installs packages on.
