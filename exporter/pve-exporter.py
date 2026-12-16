#!/usr/bin/env python3
"""Read-only host metrics the Proxmox API does not expose.

Bound to vmbr1 (10.10.10.1) on purpose: that bridge has no physical port, so
this is reachable only from containers attached to it and never from the LAN.

It also exposes a POST /action endpoint behind a fixed allowlist, which can
fstrim, restart containers and reboot the host - so callers are restricted to
EXPORTER_ALLOW (the ops dashboard), not merely to the bridge.
"""
import glob, json, os, re, subprocess, threading, time
from http.server import BaseHTTPRequestHandler, HTTPServer

BIND = os.environ.get("EXPORTER_BIND", "10.10.10.1")
PORT = int(os.environ.get("EXPORTER_PORT", "9101"))

# vmbr1 membership used to be the whole access model - the bridge has no
# physical port, and 102 was its only member. It is not the only member any
# more: the monitoring containers sit there too so the tunnel can reach them
# without putting them on the office LAN. Those are internet-facing apps, and
# this endpoint reboots the hypervisor, so membership alone is no longer
# enough. Only the ops dashboard may call it.
ALLOW = set(filter(None, os.environ.get("EXPORTER_ALLOW", "10.10.10.2").split(",")))


def read(p, d=None):
    try:
        return open(p).read().strip()
    except Exception:
        return d


# Fan speed from the embedded controller's RAM, for laptops whose fan is not
# exposed through hwmon - the HP 250 G7 publishes no fan rpm at all, and its
# ACPI fan devices stay off while the EC runs the fan itself. "offset:scale",
# read-only through ec_sys/debugfs. On the HP, byte 0x11 was found by
# sampling idle against a full load: 26 idle, 47 under load, then stepping
# down with the fan's hysteresis - hundreds of rpm. Unset everywhere else.
EC_FAN = os.environ.get("EXPORTER_EC_FAN", "")


def ec_fan():
    if not EC_FAN:
        return None
    try:
        off, mul = EC_FAN.split(":")
        with open("/sys/kernel/debug/ec/ec0/io", "rb") as f:
            f.seek(int(off, 0))
            return f.read(1)[0] * int(mul)
    except Exception:
        return None


def hwmon():
    """Fans, pwm and temperatures, keyed by the chip that owns them."""
    out = {"fans": [], "temps": {}, "pwm": []}
    for h in glob.glob("/sys/class/hwmon/hwmon*"):
        name = read(f"{h}/name", "?")
        for f in sorted(glob.glob(f"{h}/fan*_input")):
            v = read(f)
            if v and v.isdigit():
                # rpm alone says nothing about how hard the fan is working.
                # max is the ceiling and target is what the EC is aiming for -
                # rpm tracking target is the firmware doing its job, and is the
                # thing worth seeing next to it.
                base = f[:-len("_input")]
                mx, tgt = read(f"{base}_max"), read(f"{base}_target")
                out["fans"].append({
                    "chip": name, "id": os.path.basename(f), "rpm": int(v),
                    "max": int(mx) if mx and mx.isdigit() else None,
                    "target": int(tgt) if tgt and tgt.isdigit() else None})
        for f in sorted(glob.glob(f"{h}/pwm[0-9]")):
            v, en = read(f), read(f + "_enable")
            if v and v.isdigit():
                out["pwm"].append({"chip": name, "id": os.path.basename(f),
                                   "value": int(v), "enable": en})
        for f in sorted(glob.glob(f"{h}/temp*_input")):
            v = read(f)
            if not (v and v.lstrip("-").isdigit()):
                continue
            label = read(f.replace("_input", "_label")) or os.path.basename(f)
            out["temps"].setdefault(name, []).append({"label": label, "c": int(v) / 1000})
    rpm = ec_fan()
    if rpm is not None:
        out["fans"].append({"chip": "ec", "id": "fan_input", "rpm": rpm, "max": None, "target": None})
    return out


def volumes():
    """Per-volume thin allocation - the number the PVE API does not surface, and
    the one that hit 98% and wedged a container twice."""
    try:
        r = subprocess.run(
            ["lvs", "--noheadings", "--units", "g", "--nosuffix", "-o",
             "lv_name,vg_name,lv_size,data_percent,pool_lv"],
            capture_output=True, text=True, timeout=15)
        vols = []
        for line in r.stdout.strip().splitlines():
            p = line.split()
            if len(p) >= 4 and p[3]:
                vols.append({"lv": p[0], "size_g": float(p[2]),
                             "alloc_pct": float(p[3]),
                             "pool": p[4] if len(p) > 4 else None})
        return vols
    except Exception as e:
        return [{"error": str(e)}]


def network():
    """Bridge membership and link state - the dongle dropping out of vmbr0 is
    how the wired path died, and it is invisible from inside a container."""
    out = {"bridges": {}, "links": {}}
    # The host's own IPv4 per interface ("10.10.10.1/24"), so the map can say
    # which network each bridge is.
    addrs = {}
    try:
        for line in subprocess.run(["ip", "-4", "-o", "addr", "show"], capture_output=True, text=True, timeout=5).stdout.splitlines():
            f = line.split()
            if len(f) >= 4:
                addrs.setdefault(f[1], f[3])
    except Exception:
        pass
    for b in glob.glob("/sys/class/net/*/brif"):
        br = b.split("/")[-2]
        try:
            out["bridges"][br] = sorted(os.listdir(b))
        except Exception:
            out["bridges"][br] = []
    for i in glob.glob("/sys/class/net/*"):
        n = os.path.basename(i)
        if n == "lo":
            continue
        # bonding_masters is a plain file in this directory, not an interface.
        # Without this it lists as a link in state "?" and, now that outages
        # are counted per link, would accrue a tally for something that cannot
        # go down because it was never up.
        oper = read(f"{i}/operstate")
        if oper is None:
            continue
        # Byte counters, so the dashboard can draw traffic on its network map:
        # it diffs successive reads itself. On a veth the host's rx is what the
        # container sent.
        rx, tx = read(f"{i}/statistics/rx_bytes"), read(f"{i}/statistics/tx_bytes")
        out["links"][n] = {"oper": oper, "carrier": read(f"{i}/carrier", "?"),
                           "rx": int(rx) if rx and rx.isdigit() else None,
                           "tx": int(tx) if tx and tx.isdigit() else None,
                           "wireless": os.path.isdir(f"{i}/wireless"), "addr": addrs.get(n)}
    return out


def power():
    """Battery, mains and the USB-C charger contract.

    The XPS charges over USB-C PD, so the delivered power is negotiated and
    reported by the ucsi source rather than by the battery, which exposes no
    power_now on this model. Watts here are therefore the contract (voltage x
    current the source is offering), not a measurement of actual draw.
    """
    out = {"battery": None, "ac_online": None, "charger": None}
    for d in glob.glob("/sys/class/power_supply/*"):
        t = read(f"{d}/type", "")
        name = os.path.basename(d)
        if t == "Mains":
            out["ac_online"] = read(f"{d}/online") == "1"
        elif t == "Battery":
            cap = read(f"{d}/capacity")
            now, full = read(f"{d}/charge_now"), read(f"{d}/charge_full")
            volt = read(f"{d}/voltage_now")
            b = {"name": name,
                 "percent": int(cap) if cap and cap.isdigit() else None,
                 "status": read(f"{d}/status"),
                 "cycles": read(f"{d}/cycle_count"),
                 "volts": round(int(volt) / 1e6, 2) if volt and volt.isdigit() else None}
            if now and full and now.isdigit() and full.isdigit() and volt:
                b["wh_now"] = round(int(now) * int(volt) / 1e12, 1)
                b["wh_full"] = round(int(full) * int(volt) / 1e12, 1)
                b["charge_now_uah"] = int(now)
                b["charge_full_uah"] = int(full)
            out["battery"] = b
        elif t == "USB":
            cur, volt = read(f"{d}/current_now"), read(f"{d}/voltage_now")
            if cur and volt and cur.isdigit() and volt.isdigit():
                v, a = int(volt) / 1e6, int(cur) / 1e6
                out["charger"] = {"name": name, "volts": round(v, 1), "amps": round(a, 2),
                                  "watts": round(v * a, 1),
                                  "status": read(f"{d}/status"),
                                  "online": read(f"{d}/online") == "1"}
    # Time to full only means something while actually charging.
    b = out["battery"]
    if b and b.get("status") == "Charging" and out.get("charger"):
        try:
            missing_uah = b["charge_full_uah"] - b["charge_now_uah"]
            amps = out["charger"]["amps"]
            if amps > 0:
                out["minutes_to_full"] = round((missing_uah / 1e6) / amps * 60)
        except Exception:
            pass
    return out


def deploy_state():
    """Last lines of the deploy log, so the dashboard can show progress without
    a second endpoint. Append-only and small."""
    try:
        lines = open("/var/log/pve-deploy.log").read().strip().splitlines()
    except Exception:
        return {"lines": [], "running": False}
    running = (any("deploy start" in l for l in lines[-40:])
               and not any("deploy done" in l or "FAILED: fetch" in l for l in lines[-12:]))
    return {"lines": lines[-12:], "running": running}


NET_DIR = "/var/lib/netwatch"
_net_cache = {}


def _jsonl(name, last):
    """The last `last` records of a netwatch file, re-read only when it changes."""
    p = os.path.join(NET_DIR, name)
    try:
        m = os.path.getmtime(p)
    except OSError:
        return []
    c = _net_cache.get(name)
    if c and c[0] == m:
        return c[1]
    out = []
    for line in open(p).read().splitlines()[-last:]:
        try:
            out.append(json.loads(line))
        except Exception:
            pass
    _net_cache[name] = (m, out)
    return out


def internet():
    """Reachability now and over the last day, and the recent speed tests.
    The netwatch timers write the data; this only summarises it."""
    pings = _jsonl("pings.jsonl", 1440)
    log = _jsonl("speeds.jsonl", 60)  # the dashboard's speed test log; the file itself keeps every test
    speeds = log[-14:]
    mirror = _jsonl("mirror.jsonl", 400)
    if not pings and not speeds and not mirror:
        return None
    pushes = [m for m in mirror if m.get("kind") == "push"]
    syncs = [m for m in mirror if m.get("kind") == "sync" and "ms" in m]
    now = pings[-1] if pings else None
    ext = [p for p in pings if "cloudflare" in p and "google" in p]
    # An outage minute is one where neither Cloudflare nor Google answered.
    outages = [p["t"] for p in ext if p["cloudflare"]["loss"] >= 100 and p["google"]["loss"] >= 100]
    loss = (sum((p["cloudflare"]["loss"] + p["google"]["loss"]) / 2 for p in ext) / len(ext)) if ext else None
    rtts = [p["cloudflare"]["rtt"] for p in ext if p["cloudflare"]["rtt"] is not None]
    ok = [s for s in speeds if "down" in s]
    med = lambda xs: sorted(xs)[len(xs) // 2] if xs else None
    return {"now": now, "minutes": len(ext), "outage_minutes": len(outages),
            "last_outage": outages[-1] if outages else None,
            "loss_pct": round(loss, 2) if loss is not None else None,
            "rtt_avg": round(sum(rtts) / len(rtts), 1) if rtts else None,
            "speeds": speeds[-8:], "log": log, "typical_down": med([s["down"] for s in ok]),
            "typical_up": med([s["up"] for s in ok]),
            "mirror": {"pushes": pushes[-6:],
                       "sync_ms": syncs[-1]["ms"] if syncs else None,
                       "sync_ms_typical": med([s["ms"] for s in syncs[-288:]])}}


def peer():
    """The other Proxmox box's last check-in (its peer-sync), plus how old it is.

    The age is the heartbeat - peer-sync runs every 5 minutes. The content came
    from another machine, so the page escapes every string it renders."""
    for f in sorted(glob.glob("/var/log/peer/*/status.json")):
        try:
            d = json.load(open(f))
            if not isinstance(d, dict):
                raise ValueError("not an object")
            d["age_s"] = int(time.time() - os.path.getmtime(f))
            return d
        except Exception as e:
            return {"error": f"{os.path.basename(os.path.dirname(f))}: {e}"}
    return None


# Unit states are refreshed on a background thread, not inside the request.
# `pct exec` into a wedged container blocks - which has happened repeatedly on
# this box - and the dashboard polls this endpoint every 5 seconds. A stale
# reading is fine; a hung metrics endpoint is not.
WATCH_UNITS = {
    "host": ["pve-exporter", "pve-ops-none"],
    "101": ["k2-dashboard", "camrelay", "cloudflared"],
    "102": ["pve-ops", "cloudflared"],
}
UNIT_CACHE = {}


def refresh_units():
    while True:
        snap = {}
        for u in WATCH_UNITS["host"]:
            if u.endswith("-none"):
                continue
            try:
                r = subprocess.run(["systemctl", "is-active", u],
                                   capture_output=True, text=True, timeout=8)
                snap[f"host/{u}"] = r.stdout.strip() or "unknown"
            except Exception:
                snap[f"host/{u}"] = "unknown"
        for ct in ("101", "102"):
            units = WATCH_UNITS[ct]
            # lxc-attach, not pct exec: pct is Perl and costs ~0.7 s of a full
            # core per call. Five of those every 20 s kept a core in 4.8 GHz
            # turbo and spiked the Dell's Package id 0 to 100 C (2026-11-01).
            # lxc-attach answers in 10 ms; one call covers every unit.
            try:
                r = subprocess.run(["lxc-attach", "-n", ct, "--", "systemctl", "is-active", *units],
                                   capture_output=True, text=True, timeout=10)
                states = r.stdout.split() + ["unknown"] * len(units)
                for u, st in zip(units, states):
                    snap[f"{ct}/{u}"] = st
            except Exception:
                for u in units:
                    snap[f"{ct}/{u}"] = "unreachable"
        UNIT_CACHE.clear()
        UNIT_CACHE.update(snap)
        time.sleep(20)


# CT 109's headless Orca server has no web UI, so its state comes from its CLI, as
# the user `anthony` whose user unit runs it. Same shape as the home box's exporter
# (home-devops, CT 106) because both boxes run the same page. Same background-thread
# rule as the units: a wedged CT must not hang /metrics. Each call is ~0.3 s of node,
# so once a minute, not on the 20 s unit cadence.
ORCA_CT = "109"
ORCA_CACHE = {}


def orca_cli(*args):
    r = subprocess.run(["lxc-attach", "-n", ORCA_CT, "--", "runuser", "-u", "anthony", "--",
                        "env", "HOME=/home/anthony", "XDG_RUNTIME_DIR=/run/user/1000",
                        "/opt/orca-server/bin/orca-ide", *args, "--json"],
                       capture_output=True, text=True, timeout=20)
    d = json.loads(r.stdout)
    if not d.get("ok"):
        raise RuntimeError(str(d.get("error") or "not ok")[:200])
    return d["result"]


def orca_summary():
    wts = orca_cli("worktree", "ps")["worktrees"]
    limits = orca_cli("account", "list")["rateLimits"]

    def lim(p):
        x = limits.get(p) or {}
        if x.get("status") != "ok":
            return None
        w = lambda k: {"pct": x[k]["usedPercent"], "resets": x[k].get("resetDescription")} if x.get(k) else None
        return {"session": w("session"), "weekly": w("weekly")}
    return {"repos": len(orca_cli("repo", "list")["repos"]),
            "worktrees": len([w for w in wts if not w.get("isArchived")]),
            "active": len([w for w in wts if w.get("liveTerminalCount") or w.get("hasAttachedPty")]),
            "terminals": sum(w.get("liveTerminalCount") or 0 for w in wts),
            "agents": len(orca_cli("agent", "list")["agents"]),
            "limits": {p: lim(p) for p in ("claude", "codex") if lim(p)},
            "at": int(time.time())}


def refresh_orca():
    while True:
        try:
            s = orca_summary()
        except Exception as e:
            s = {"error": f"{type(e).__name__}: {e}"[:200], "at": int(time.time())}
        ORCA_CACHE.clear()
        ORCA_CACHE.update(s)
        time.sleep(60)


# What each Dell thermal profile implies for the CPU.
#
# The governor is nearly inert here: intel_pstate's powersave still boosts to
# full turbo, which is why toggling it looks like it does nothing. The knob
# that actually moves this hardware is energy_performance_preference, measured
# on this box at 4776 MHz for "performance" against 800 MHz for "power" - a six
# times swing where the governor showed none. Both are set, EPP because it
# works and the governor because leaving it contradicting the profile is how
# you end up in "quiet" with every core pinned.
#
# Fans are deliberately absent. Every write path the kernel offers is refused
# on this model - sysfs pwm, pwm_enable, and the /proc/i8k ioctl behind i8kctl
# - with and without force=1, because dell_smm_hwmon binds over WMI here and
# the firmware exposes no fan-set capability. The EC owns fan speed, and it
# does the job: 0 rpm at 43 C, 3225 rpm at 82 C.
EPP_PATH = "/sys/devices/system/cpu/cpu*/cpufreq/energy_performance_preference"
PROFILE_CPU = {
    "performance": ("performance", "performance"),
    "balanced": ("powersave", "balance_performance"),
    "cool": ("powersave", "balance_power"),
    "quiet": ("powersave", "power"),
}


def write_all(pattern, value):
    """Write one value to every matching cpu sysfs file. Returns the errors."""
    errs = []
    for f in glob.glob(pattern):
        try:
            open(f, "w").write(value)
        except Exception as e:
            errs.append(str(e))
    return errs


def profile_paths():
    """Where the Dell firmware thermal mode lives.

    Two sysfs locations expose the same control - the legacy ACPI file and the
    newer platform-profile class - and which of them is writable varies by
    kernel version, so collect both rather than assume one."""
    return ([p for p in ["/sys/firmware/acpi/platform_profile"] if os.path.exists(p)]
            + sorted(glob.glob("/sys/class/platform-profile/*/profile")))


def profile_choices():
    for p in (["/sys/firmware/acpi/platform_profile_choices"]
              + sorted(glob.glob("/sys/class/platform-profile/*/choices"))):
        v = read(p)
        if v:
            return v.split()
    return []


def cpu():
    g = read("/sys/devices/system/cpu/cpu0/cpufreq/scaling_governor", "?")
    la = read("/proc/loadavg", "").split()[:3]
    avail = read("/sys/devices/system/cpu/cpu0/cpufreq/scaling_available_governors", "")
    return {"governor": g, "loadavg": la,
            # What the kernel actually offers, so the dashboard can list real
            # options rather than assuming performance/powersave.
            "available": avail.split() if avail else [],
            "driver": read("/sys/devices/system/cpu/cpu0/cpufreq/scaling_driver", "?"),
            # The Dell firmware thermal mode, which is a different thing from
            # the governor and is the one that actually moves the fans. The
            # governor only picks CPU frequencies; on intel_pstate even
            # "powersave" still boosts to full turbo under load, which is why
            # toggling it looks like it does nothing.
            "profile": (read(profile_paths()[0]) if profile_paths() else None),
            "profiles": profile_choices(),
            # The knob that actually throttles this CPU. Worth showing next to
            # the governor precisely because the governor is the one people
            # expect to matter and it is the one that does not.
            "epp": read("/sys/devices/system/cpu/cpu0/cpufreq/"
                        "energy_performance_preference")}


# ----------------------------------------------------------------- actions
# This turns a read-only exporter into something that can change the host, so
# the surface is deliberately narrow:
#   * a fixed allowlist - the caller picks an action name, never a command
#   * arguments are validated against reality (a real container id, a governor
#     the kernel actually offers), not just pattern-matched
#   * subprocess is called with an argument list, so there is no shell to inject
#     into even if validation were wrong
#   * it listens only on vmbr1, which has no physical port
def container_ids():
    try:
        r = subprocess.run(["pct", "list"], capture_output=True, text=True, timeout=15)
        return {line.split()[0] for line in r.stdout.splitlines()[1:] if line.split()}
    except Exception:
        return set()


def governors():
    v = read("/sys/devices/system/cpu/cpu0/cpufreq/scaling_available_governors", "")
    return set(v.split()) if v else set()


def run(cmd, timeout=180):
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    return {"ok": r.returncode == 0, "rc": r.returncode,
            "out": (r.stdout or "").strip()[-800:],
            "err": (r.stderr or "").strip()[-800:]}


def do_action(body):
    act = str(body.get("do", ""))

    if act in ("fstrim", "ct_reboot", "ct_start", "ct_stop"):
        ct = str(body.get("ct", ""))
        if ct not in container_ids():
            return {"ok": False, "err": f"unknown container {ct!r}"}
        cmd = {"fstrim":    ["pct", "fstrim", ct],
               "ct_reboot": ["pct", "reboot", ct],
               "ct_start":  ["pct", "start", ct],
               "ct_stop":   ["pct", "stop", ct]}[act]
        return run(cmd, timeout=300)

    if act == "deploy":
        branch = str(body.get("branch", "main"))
        # Must start alphanumeric and contain no "..": a leading dash would let
        # a branch name become a git option (--upload-pack=...), and ".." is
        # traversal. An earlier version allowed both.
        if (not re.match(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,79}$", branch)
                or ".." in branch):
            return {"ok": False, "err": f"bad branch name {branch!r}"}
        # Detached: pve-deploy restarts this very process at the end, so the
        # response has to be sent before that happens.
        subprocess.Popen(["setsid", "/usr/local/sbin/pve-deploy", branch],
                         start_new_session=True,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         stdin=subprocess.DEVNULL)
        return {"ok": True, "out": f"deploy started on {branch}"}

    if act == "speedtest":
        # Started, not awaited: a test takes most of a minute, and the result
        # lands in the speed history where the page already reads it.
        r = run(["systemctl", "start", "--no-block", "netwatch-speed.service"], 15)
        return {"ok": r["ok"], "out": "speed test started - result in about a minute", "err": r["err"]}

    if act == "host_reboot":
        # Requires an explicit confirmation string in the body. Every other
        # action here is recoverable from this same dashboard; this one takes
        # the dashboard down with it, so a stray or replayed request must not
        # be enough to trigger it.
        if body.get("confirm") != "REBOOT-PVE-CODE1":
            return {"ok": False, "err": "host_reboot requires confirm=REBOOT-PVE-CODE1"}
        # +1 so the HTTP response is delivered before the box goes away.
        return run(["shutdown", "-r", "+1", "reboot requested from ops dashboard"], 30)

    if act == "nic_rejoin":
        # The dongle re-enumerates and comes back outside the bridge. Bringing
        # it up and re-adding it is the whole fix; nothing else is touched.
        a = run(["ip", "link", "set", "nic0", "up"], 30)
        b = run(["ip", "link", "set", "nic0", "master", "vmbr0"], 30)
        return {"ok": a["ok"] and b["ok"], "out": "nic0 up + rejoined vmbr0",
                "err": (a["err"] + " " + b["err"]).strip()}

    if act == "governor":
        g = str(body.get("value", ""))
        if g not in governors():
            return {"ok": False, "err": f"governor {g!r} not offered by this kernel"}
        errs = []
        for f in glob.glob("/sys/devices/system/cpu/cpu*/cpufreq/scaling_governor"):
            try:
                open(f, "w").write(g)
            except Exception as e:
                errs.append(str(e))
        return {"ok": not errs, "out": f"governor -> {g}", "err": "; ".join(errs[:3])}

    if act == "platform_profile":
        v = str(body.get("value", ""))
        choices = profile_choices()
        if v not in choices:
            return {"ok": False,
                    "err": f"profile {v!r} not offered (have: {' '.join(choices) or 'none'})"}
        # Both paths drive the same firmware control, so the first write that
        # lands is the whole job.
        errs = []
        wrote = False
        for path in profile_paths():
            try:
                open(path, "w").write(v)
                wrote = True
                break
            except Exception as e:
                errs.append(f"{path}: {e}")
        if not wrote:
            return {"ok": False,
                    "err": "; ".join(errs[:3]) or "no platform_profile control on this host"}

        # The profile sets the thermal envelope; the governor decides whether
        # the CPU tries to fill it. Left independent, "quiet" with the governor
        # still pinned to performance is the combination that cooks this box -
        # so one control moves both. The governor can still be set on its own
        # afterwards for a deliberate mismatch.
        notes = []
        g, epp = PROFILE_CPU.get(v, (None, None))
        if g and g in governors():
            errs = write_all("/sys/devices/system/cpu/cpu*/cpufreq/scaling_governor", g)
            notes.append(f"governor -> {g}" if not errs else f"governor FAILED ({errs[0]})")
        if epp:
            errs = write_all(EPP_PATH, epp)
            notes.append(f"epp -> {epp}" if not errs else f"epp FAILED ({errs[0]})")
        return {"ok": True, "out": ", ".join([f"platform profile -> {v}"] + notes)}

    return {"ok": False, "err": f"unknown action {act!r}"}


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def allowed(self):
        """Reject before reading the body, so an unknown peer cannot even
        submit one. Checked on GET too: the metrics carry the host's whole
        hardware inventory."""
        if self.client_address[0] in ALLOW:
            return True
        self.send_error(403)
        return False

    def do_POST(self):
        if not self.allowed():
            return
        if self.path != "/action":
            self.send_error(404)
            return
        n = int(self.headers.get("Content-Length", 0) or 0)
        if n > 4096:
            self.send_error(413)
            return
        try:
            body = json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            body = {}
        try:
            res = do_action(body)
        except Exception as e:
            res = {"ok": False, "err": f"{type(e).__name__}: {e}"}
        out = json.dumps(res).encode()
        self.send_response(200 if res.get("ok") else 400)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def do_GET(self):
        if not self.allowed():
            return
        if self.path != "/metrics":
            self.send_error(404)
            return
        body = json.dumps({"hwmon": hwmon(), "volumes": volumes(),
                           "network": network(), "cpu": cpu(),
                           "power": power(), "deploy": deploy_state(),
                           "peer": peer(), "internet": internet(),
                           "units": dict(UNIT_CACHE), "orca": dict(ORCA_CACHE) or None}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


if __name__ == "__main__":
    threading.Thread(target=refresh_units, daemon=True).start()
    threading.Thread(target=refresh_orca, daemon=True).start()
    HTTPServer((BIND, PORT), H).serve_forever()
