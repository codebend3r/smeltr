#!/bin/bash
# Rolling-queue replenishment for the 4K HEVC re-encode job.
#
# RULE: keep 10 movie folders staged on the Crucial X9. When the count drops to 9 or fewer,
# COPY (never move) the highest-bitrate eligible 4K movie from the library onto the X9.
# The library keeps its original until that movie's encode finishes and syncs back.
#
# Eligible = in Vhagar or Vermithor "Media/4K Movies", NOT already staged on the X9,
# NOT already re-encoded (any file in its library folder named HEVC), and NOT on the SKIP list below.
#
# SKIP LIST (never stage, never encode):
#   - Skyscraper (2018), Timecop (1994), Mechanic Resurrection (2016) — user directive 2026-09-06
#
# Usage: ./.replenish-queue.sh [--dry-run] [--target N]
set -euo pipefail

X9="/Volumes/Crucial X9/4K Movies"
# The dashboard's pause-all-transfers button: pull nothing new. The driver calls this
# script directly (not only the replenisher tick), so the marker is honoured HERE too.
if [ -f "$X9/.transfers-paused" ]; then
  echo "transfers paused from the dashboard (.transfers-paused) — not pulling"; exit 0
fi

# Dashboard queue overrides (skip list + hand priority), written by Smeltr
# through an atomic replace -- safe to read at any moment.
OV="${SMELTR_DIR:-$HOME/Developer/git/smeltr}/queue_overrides.json"
JSON="/tmp/bitrates-4k-combined.json"
# X9 index override: /tmp is wiped by reboots and took replenishment down on 2026-08-19.
# Prefer the X9 copy; rebuild it with .scan-bitrates.sh when it is missing or stale.
[ -f "$X9/.bitrates-4k-combined.json" ] && JSON="$X9/.bitrates-4k-combined.json"
if [ ! -f "$JSON" ]; then
  echo "bitrate index missing — rebuilding with .scan-bitrates.sh"
  bash "$X9/.scan-bitrates.sh" || { echo "index rebuild failed" >&2; exit 1; }
  JSON="$X9/.bitrates-4k-combined.json"
fi
TARGET=10
# THE STAGING FOLDER HOLDS 10-18 MOVIES, ALWAYS (operator's rule, 2026-09-06).
# TARGET is the trigger (below it, replenish); FILL is how far one run tops
# up, sitting above the trigger so a finished encode does not immediately put
# the count back under it; MAX is the ceiling no run may cross. The old
# "3 per run" cap is gone -- every pull is still gated on free space below.
FILL=14
MAX=18
# Room the ENCODES need, kept free on top of every pull (2026-09-08). The gate
# below used to reserve 10 GiB beside the source, which is room for a pull
# and not for the encode written next to it: the drive reached 0 bytes free
# at 06:43 and five titles errored in an hour. Two encodes' worth at the top
# of the band (~2 x 0.8 x 70 GiB) plus margin.
ENCODE_RESERVE_KB=157286400   # 150 GiB
DRY=false
while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run)  DRY=true; shift ;;
    --target)   TARGET="${2:?--target needs a value}"; shift 2 ;;
    --target=*) TARGET="${1#*=}"; shift ;;
    *) echo "unknown arg: $1" >&2; exit 2 ;;
  esac
done
case "$TARGET" in ''|*[!0-9]*) echo "--target must be a number, got '$TARGET'" >&2; exit 2 ;; esac

# Single-instance lock. Two concurrent runs previously raced on a shared temp file and
# over-staged: one run's pick list was overwritten by another's, so it kept walking down a
# 30-item list and started copying films nobody asked for (2026-08-17, Indecent Proposal
# killed mid-copy at 24/76 GB). Never allow a second instance.
LOCK="$X9/.replenish.lock"
if ! mkdir "$LOCK" 2>/dev/null; then
  echo "another replenish is running (lock: $LOCK) — exiting"; exit 0
fi
trap 'rmdir "$LOCK" 2>/dev/null' EXIT INT TERM

# Per-run temp file. NEVER a fixed path — that was the actual race.
PICKS=$(mktemp -t replenish-picks) || exit 1
CANDS=$(mktemp -t replenish-cands) || exit 1
SSHERR=$(mktemp -t replenish-ssherr) || exit 1
trap 'rm -f "$PICKS" "$CANDS" "$SSHERR"; rmdir "$LOCK" 2>/dev/null' EXIT INT TERM

# LAYOUT (2026-09-07): movie folders live in $X9/queue; a pull lands there.
# A folder still at the root is the old layout and counts until the driver
# moves it. complete/ is never a slot: a finished title is not work.
STAGE="$X9/queue"
mkdir -p "$STAGE"
COUNT=$( { find "$STAGE" -mindepth 1 -maxdepth 1 -type d ! -name ".*" 2>/dev/null
           find "$X9" -mindepth 1 -maxdepth 1 -type d ! -name ".*" ! -name queue ! -name complete 2>/dev/null
         } | wc -l | tr -d ' ')
# A staged folder the user has SKIPPED on the dashboard must not hold one of
# the queue slots, or skipping a staged title would never pull the next one in.
if [ -f "$OV" ]; then
  SKIPPED_STAGED=$(python3 - "$X9" "$OV" <<'PYEOF2'
import json, os, sys
x9, ov = sys.argv[1], sys.argv[2]
try:
    sk = {s.lower() for s in json.load(open(ov)).get("skip", []) if isinstance(s, str)}
except Exception:
    sk = set()
def staged(x9):
    for parent in (os.path.join(x9, 'queue'), x9):
        try:
            names = os.listdir(parent)
        except OSError:
            continue
        for n in names:
            if n.startswith('.') or n in ('queue', 'complete'): continue
            if os.path.isdir(os.path.join(parent, n)): yield n
print(sum(1 for n in staged(x9) if n.lower() in sk))
PYEOF2
  )
  case "$SKIPPED_STAGED" in ''|*[!0-9]*) SKIPPED_STAGED=0 ;; esac
  if [ "$SKIPPED_STAGED" -gt 0 ]; then
    echo "($SKIPPED_STAGED staged folder(s) hand-skipped - not counted as queue slots)"
    COUNT=$((COUNT - SKIPPED_STAGED))
  fi
fi
# An ERRORED staged folder is not a queue slot either. It holds a source (and
# often a finished output) that nothing will encode until a human deletes its
# .error-<title> marker, so counting it keeps the drive "full" of work the
# driver structurally cannot pick. On 2026-09-06 six of seven staged folders
# were errored: the driver idled while this script reported it was above
# threshold. Same reasoning as the hand-skipped discount above.
ERRORED_STAGED=$(python3 - "$X9" <<'PYEOF3'
import os, sys
x9 = sys.argv[1]
def staged(x9):
    for parent in (os.path.join(x9, 'queue'), x9):
        try:
            names = os.listdir(parent)
        except OSError:
            continue
        for nm in names:
            if nm.startswith('.') or nm in ('queue', 'complete'): continue
            if os.path.isdir(os.path.join(parent, nm)): yield nm
n = 0
for name in staged(x9):
    if os.path.exists(os.path.join(x9, ".error-" + name)):
        n += 1
print(n)
PYEOF3
)
case "$ERRORED_STAGED" in ''|*[!0-9]*) ERRORED_STAGED=0 ;; esac
if [ "$ERRORED_STAGED" -gt 0 ]; then
  echo "($ERRORED_STAGED staged folder(s) in the error state - not counted as queue slots)"
  COUNT=$((COUNT - ERRORED_STAGED))
fi
# A DONE staged folder (no-delete policy: judged good, kept beside its source
# under .done-<title>) is not a queue slot either. The driver never re-picks
# it, so counting it holds the drive "full" of work that is already finished:
# on 2026-09-07 five done folders plus five mis-picks made 10 of 10 and the
# replenisher refused to pull while the driver idled with nothing startable.
DONE_STAGED=$(python3 - "$X9" <<'PYEOF4'
import os, sys
x9 = sys.argv[1]
def staged(x9):
    for parent in (os.path.join(x9, 'queue'), x9):
        try:
            names = os.listdir(parent)
        except OSError:
            continue
        for nm in names:
            if nm.startswith('.') or nm in ('queue', 'complete'): continue
            if os.path.isdir(os.path.join(parent, nm)): yield nm
n = 0
for name in staged(x9):
    if os.path.exists(os.path.join(x9, ".done-" + name)):
        n += 1
print(n)
PYEOF4
)
case "$DONE_STAGED" in ''|*[!0-9]*) DONE_STAGED=0 ;; esac
if [ "$DONE_STAGED" -gt 0 ]; then
  echo "($DONE_STAGED staged folder(s) done and kept in place - not counted as queue slots)"
  COUNT=$((COUNT - DONE_STAGED))
fi
echo "staged on X9: $COUNT (target $TARGET)"
if [ "$COUNT" -gt $((TARGET - 1)) ]; then
  echo "above threshold — no replenishment needed"
  exit 0
fi

if [ "$COUNT" -lt 0 ]; then COUNT=0; fi
NEED=$((FILL - COUNT))
if [ $((COUNT + NEED)) -gt "$MAX" ]; then NEED=$((MAX - COUNT)); fi
[ "$NEED" -lt 1 ] && NEED=1

# ---- THE DOWNLOAD BUDGET (operator's rule, 2026-09-07) -----------------------
# "The budget has always and only been for the number of files downloaded and
# ready to be encoded, not the actual encoding." `download_budget` beside the
# ledger is an integer; `downloads_done` counts every pull this script lands
# (and every dashboard stage pull that commits). At the budget this script
# pulls NOTHING MORE -- the driver goes on encoding whatever is staged and
# stops on its own when that runs out. The old `encode_budget`/`encode_done`
# pair counted JUDGED ENCODES in .autopilot.sh and wrote the pause flag; that
# was the wrong quantity and is gone. Raise or clear the budget to pull again;
# `echo 0 > downloads_done` starts a new batch.
# Absent files are the NORMAL case (no budget = no cap). Under `set -e` a
# failed `< file` redirection aborts the whole run -- which it did on
# 2026-09-07 14:47, one tick after this landed, with the queue at 2 of 10.
SMELTR_HOME="${SMELTR_DIR:-$HOME/Developer/git/smeltr}"
BUDGET=""; DONE_DL=0
if [ -f "$SMELTR_HOME/download_budget" ]; then
  BUDGET=$(tr -cd '0-9' < "$SMELTR_HOME/download_budget" || true)
fi
if [ -f "$SMELTR_HOME/downloads_done" ]; then
  DONE_DL=$(tr -cd '0-9' < "$SMELTR_HOME/downloads_done" || true)
fi
case "$DONE_DL" in ''|*[!0-9]*) DONE_DL=0 ;; esac
if [ -n "$BUDGET" ]; then
  if [ "$DONE_DL" -ge "$BUDGET" ]; then
    echo "BUDGET REACHED: $DONE_DL of $BUDGET downloads - not pulling (raise or clear download_budget to continue)"
    exit 0
  fi
  if [ "$NEED" -gt $((BUDGET - DONE_DL)) ]; then
    NEED=$((BUDGET - DONE_DL))
    echo "download budget: $DONE_DL of $BUDGET used - capping this run at $NEED"
  fi
fi
echo "need $NEED more (fill to $FILL, ceiling $MAX)"

# Rebuild candidate list fresh each run so newly-synced movies are excluded correctly.
# The 4K stop threshold: SMELTR_STOP_MBPS_4K (Mb/s), then the old name
# SMELTR_STOP_MBPS, each from the environment then the repo's .env, else 47 --
# the same order and fallback as core.stop_mbps("4k"). A 1080p title is held
# to SMELTR_STOP_MBPS_1080P instead (else 30, core.DEFAULT_STOP_MBPS_1080P):
# the two tiers stop independently.
env_mbps() {
  local v="${!1:-}"
  if [ -z "$v" ] && [ -f "$SMELTR_HOME/.env" ]; then
    v=$(sed -n "s/^[[:space:]]*$1[[:space:]]*=[[:space:]]*['\"]\{0,1\}\([0-9.]*\).*/\1/p" "$SMELTR_HOME/.env" | tail -1 || true)
  fi
  printf '%s' "$v"
}
STOP_MBPS=$(env_mbps SMELTR_STOP_MBPS_4K)
[ -n "$STOP_MBPS" ] || STOP_MBPS=$(env_mbps SMELTR_STOP_MBPS)
STOP_MBPS="${STOP_MBPS:-47}"
STOP_MBPS_1080P=$(env_mbps SMELTR_STOP_MBPS_1080P)
STOP_MBPS_1080P="${STOP_MBPS_1080P:-30}"
python3 - "$JSON" "$X9" "$OV" "$STOP_MBPS" "$STOP_MBPS_1080P" <<'PYEOF' > "$CANDS"
import json, os, re, sys, unicodedata
# Every name is compared and shipped in NFC (2026-12-04). The scan reads the
# library through the macOS SMB mount, which hands back DECOMPOSED names
# ("A" + combining accent), while the NAS stores them PRECOMPOSED. The ssh
# stat then found no such file, the probe read that as "library moved", and
# TÁR (2022) was skipped silently on every tick, never logged once.
def nfc(s):
    return unicodedata.normalize('NFC', s)
jsonp, x9 = sys.argv[1], sys.argv[2]
ovp = sys.argv[3] if len(sys.argv) > 3 else ''
stop_mbps = float(sys.argv[4])
stop_mbps_1080p = float(sys.argv[5])

# Mirrors pipeline/core.py: LIBRARY_ROOT_TIERS, is_output(), tier_of() and
# shadowed_folders(). This script cannot import core; keep them identical.
ROOT_TIERS = {
    '/Volumes/Vhagar/Media/4K Movies': '4k',
    '/Volumes/Vermithor/Media/4K Movies': '4k',
    '/Volumes/Vermithor/Media/4K Family Movies': '4k',
    '/Volumes/Meleys/Media/Movies': '1080p',
}
OUTPUT_RE = re.compile(r'(?:2160|1080)p HEVC', re.I)
RES_RE = re.compile(r'(2160|1080)p', re.I)
def root_of(p):
    for r in ROOT_TIERS:
        if p.startswith(r + '/'):
            return r
    return None
def tier_of(p):
    m = RES_RE.search(os.path.basename(p))
    if m:
        return '4k' if m.group(1) == '2160' else '1080p'
    return ROOT_TIERS.get(root_of(p), '4k')
d = json.load(open(jsonp))
# Already on the drive: queue/ (waiting), complete/ (finished, kept), or a
# legacy folder at the root. Any of the three means never pull it again.
onx9 = set()
for parent in (os.path.join(x9, 'queue'), os.path.join(x9, 'complete'), x9):
    try:
        onx9.update(nfc(n).lower() for n in os.listdir(parent) if not n.startswith('.'))
    except OSError:
        pass

# Never stage or encode these, regardless of bitrate. Substring match on the full path, lowercased.
SKIP = (# operator blacklist 2026-09-06 -- mirrors pipeline/core.py SKIP.
        # Bloodsport (1988) un-blacklisted 2026-09-15 and Lord of the Rings
        # 2026-10-17; each dropped from both copies.
        'skyscraper (2018)', 'timecop (1994)', 'mechanic resurrection (2016)')

# Dashboard overrides: skipped titles are never staged; hand-prioritised
# titles are staged FIRST, in the chosen order, so a reorder on the dashboard
# also decides what gets pulled from the library next.
try:
    ov = json.load(open(ovp)) if ovp and os.path.exists(ovp) else {}
except Exception:
    ov = {}
user_skip = {nfc(s).lower() for s in ov.get('skip', []) if isinstance(s, str)}
# Every title the ledger has recorded, by folder name. ledger.jsonl sits
# beside queue_overrides.json; unreadable reads as "nothing recorded", which
# only ever risks a redundant pull, never a missed one.
recorded = set()
try:
    with open(os.path.join(os.path.dirname(ovp), 'ledger.jsonl')) as lf:
        for line in lf:
            try:
                t = json.loads(line).get('title')
            except Exception:
                continue
            if isinstance(t, str):
                recorded.add(nfc(t).lower())
except Exception:
    pass
rank = {nfc(s).lower(): i for i, s in enumerate(ov.get('priority', []))
        if isinstance(s, str)}

MIN_BPS = {'4k': stop_mbps * 1000 * 1000, '1080p': stop_mbps_1080p * 1000 * 1000}
homes = {}
for f in d['files']:
    hp = nfc(f['path'])
    hr = root_of(hp)
    if hr:
        homes.setdefault(os.path.basename(os.path.dirname(hp)).lower(), set()).add(hr)
shadowed = {(n, r) for n, rs in homes.items() if len(rs) > 1
            for r in rs if ROOT_TIERS[r] == '1080p'}
picks = []
for f in d['files']:
    p = nfc(f['path'])
    base = os.path.basename(p)
    folder = os.path.basename(os.path.dirname(p))
    if any(s in p.lower() for s in SKIP):  # user skip list
        continue
    if folder.lower() in user_skip:       # dashboard skip list
        continue
    if OUTPUT_RE.search(base):            # already re-encoded
        continue
    # A 1080p-root title whose folder name also exists under another root is
    # never staged: the staging folder, the markers and the driver's library
    # lookup are keyed on the folder name alone.
    if (folder.lower(), root_of(p)) in shadowed:
        continue
    if folder.lower() in onx9:            # already staged
        continue
    # A title in the ERROR state (its .error-<title> marker exists, even if
    # the folder itself was removed by hand) is unpickable until a human
    # clears the marker -- pulling it fills a slot with ~60 GB that cannot
    # encode. 2026-09-06.
    if os.path.exists(os.path.join(x9, '.error-' + folder)):
        continue
    # A FINISHED title never comes back (2026-09-10). Since the pusher
    # (ops/push-complete.sh) sends a finished encode back to the NAS and
    # removes its X9 folder, the library still lists the ORIGINAL at its
    # full bitrate and the folder is no longer "on the drive" -- the two
    # checks above would pull it again into a slot nothing can encode. The
    # .done- / .pushed- markers outlive the folder, and the ledger is the
    # record of record.
    if os.path.exists(os.path.join(x9, '.done-' + folder)) or \
       os.path.exists(os.path.join(x9, '.pushed-' + folder)):
        continue
    # ...unless the operator pinned it on the dashboard: a `priority` entry
    # is the one way to re-stage a recorded title without editing the ledger.
    if folder.lower() in recorded and folder.lower() not in rank:
        continue
    # Below its tier's stop threshold a title is never encoded (mirrors
    # core.STOP_MBPS_4K / STOP_MBPS_1080P). With every bitrate 0 on
    # 2026-09-07 this loop pulled five titles alphabetically; a threshold
    # here means a broken index pulls NOTHING rather than the wrong things.
    if (f.get('overall_bitrate') or 0) < MIN_BPS[tier_of(p)]:
        continue
    picks.append((p, folder, f.get('overall_bitrate') or 0))
picks.sort(key=lambda t: (rank.get(t[1].lower(), len(rank)), -t[2]))
for p, folder, br in picks:
    print(f"{br}\t{folder}\t{p}")
PYEOF

# Stat LAZILY, best candidate first, and stop at $NEED. Every candidate
# used to be stat'd over SMB before the sort -- 1400 round trips, and at
# the ~1 s each the NAS answers under load that is a twenty-minute pick
# during which nothing downloads (2026-09-07 08:24). Now it is $NEED stats
# plus however many have moved since the scan.
# OVER SSH, NEVER THE SMB MOUNT (operator's rule, repeated 2026-09-07). The
# size feeds the free-space gate and the exists check drops a title the
# library has moved since the scan; both come from the NAS by ssh, using
# the same host/path map .ssh-xfer.sh pulls with. A stat over the mounted
# share hung this pick for minutes under load.
# FROM BASH, NEVER FROM PYTHON (2026-10-20). macOS Local Network privacy
# denies a Homebrew python3 child under launchd ("No route to host") while
# the same ssh from bash goes through, so every probe failed, the launchd
# replenisher said "nothing left" for five days, and the driver stopped.
# The same round trip lists the title's folder. Any file in it named HEVC
# means the title was already re-encoded (operator's rule, 2026-10-17): the
# scan index lags the library, so the folder on the NAS is what decides.
# Single-quoted for the NAS shell, in bash: a quoting helper that shells out
# would turn its own failure into an empty path and every title into "moved".
SQ="'"
q() { printf "'%s'" "${1//$SQ/$SQ\\$SQ$SQ}"; }
remote_for() {
  local share rest
  case "$1" in
    /Volumes/Vhagar/*)    RHOST=crivas@192.168.50.6; share=Vhagar ;;
    /Volumes/Vermithor/*) RHOST=crivas@192.168.50.3; share=Vermithor ;;
    /Volumes/Meleys/*)    RHOST=crivas@192.168.50.2; share=Meleys ;;
    *) return 1 ;;
  esac
  rest=${1#/Volumes/"$share"/}
  RPATH="/volume1/$share/$rest"
  # The library root, e.g. /volume1/Vhagar/Media/4K Movies. Checked on every
  # probe so a NAS that answers with its volume gone is not a finished library.
  RROOT="/volume1/$share/${rest%%/*}"; rest=${rest#*/}; RROOT="$RROOT/${rest%%/*}"
}
# An unreachable NAS is NOT a finished library. A host is written off for the
# rest of the run (one line, not 160 timeouts) when ssh never got a shell
# (255), the library root is missing (254), or the probe outlived
# PROBE_TIMEOUT (killed by the alarm, 142) -- ConnectTimeout bounds only the
# connect, and a stat stalled under load once held this pick for minutes. Any
# written-off host means the run cannot end in .replenish-empty.
PROBE_TIMEOUT="${SMELTR_PROBE_TIMEOUT:-30}"
CHOSEN=0
UNREACHABLE=""
while IFS=$'\t' read -r br folder path; do
  [ "$CHOSEN" -ge "$NEED" ] && break
  remote_for "$path" || continue
  case " $UNREACHABLE " in *" $RHOST "*) continue ;; esac
  # `-n` and `< /dev/null`: this loop reads $CANDS on stdin (the 2026-09-07 bug).
  # `perl -e alarm ... exec` is the time limit macOS lacks `timeout` for; the
  # exec keeps ssh a direct child of bash.
  out=$(perl -e 'alarm shift; exec @ARGV' "$PROBE_TIMEOUT" \
          ssh -n -o BatchMode=yes -o ConnectTimeout=10 \
              -o ServerAliveInterval=5 -o ServerAliveCountMax=3 "$RHOST" \
              "test -d $(q "$RROOT") || exit 254; stat -c%s $(q "$RPATH") && ls -1 $(q "${RPATH%/*}")" \
          < /dev/null 2> "$SSHERR") && rc=0 || rc=$?   # set -e: a failed probe is data
  why=""
  case "$rc" in
    255) why="did not answer ($(tail -1 "$SSHERR"))" ;;
    254) why="answered but $RROOT is missing" ;;
    142) why="did not finish a size check within ${PROBE_TIMEOUT}s" ;;
  esac
  if [ -n "$why" ]; then
    echo "  NAS CHECK FAILED: $RHOST $why - skipping its titles this run"
    UNREACHABLE="$UNREACHABLE $RHOST"
    continue
  fi
  # Library moved on since the scan. Said out loud: a silent skip here hid
  # TÁR (2022) for weeks behind a spelling mismatch (2026-12-04).
  [ "$rc" -eq 0 ] || { echo "  skip $folder: not found on the NAS ($(tail -1 "$SSHERR"))"; continue; }
  # No pipes on $out: under pipefail a long listing SIGPIPEs `sed | grep -q`.
  sz=${out%%$'\n'*}
  case "$sz" in ''|*[!0-9]*) continue ;; esac
  # The SOURCE itself is excluded: a release named "Remux-2160p Proper
  # HEVC.mkv" is an original, not a re-encode (Silence of the Lambs,
  # 2026-11-13, skipped every tick for days).
  src_base=${path##*/}
  hevc_other=false
  while IFS= read -r fl; do
    [ "$fl" = "$src_base" ] && continue
    case "$fl" in *[Hh][Ee][Vv][Cc]*) hevc_other=true; break ;; esac
  done <<< "${out#*$'\n'}"
  if [ "$hevc_other" = true ]; then
    echo "  skip $folder: an HEVC file is already in its library folder"
    continue
  fi
  printf '%s\t%s\t%s\t%s\n' "$br" "$sz" "$folder" "$path" >> "$PICKS"
  CHOSEN=$((CHOSEN + 1))
done < "$CANDS"

# Nothing left to stage -> say so in a file the driver can read. Removed the
# moment a pull lands, so a stale one can never outlive a refilled drive.
EMPTY="$X9/.replenish-empty"
if ! grep -q . "$PICKS" && [ -n "$UNREACHABLE" ]; then
  echo "NAS UNREACHABLE (${UNREACHABLE# }) - nothing picked, but the library is NOT marked empty"
  rm -f "$EMPTY"
  exit 0
fi
if ! grep -q . "$PICKS"; then
  echo "nothing left to stage above the threshold"
  date '+%Y-%m-%d %H:%M:%S' > "$EMPTY"
  exit 0
fi
rm -f "$EMPTY"

while IFS=$'\t' read -r br size folder path; do
  [ -z "${path:-}" ] && continue
  printf 'PICK %.1f Mb/s  %s\n' "$(echo "$br" | awk '{print $1/1000000}')" "$folder"
  if $DRY; then continue; fi
  # Free-space gate: never start a pull the drive cannot hold. Source size
  # plus ENCODE_RESERVE_KB for the encodes written alongside it.
  avail_kb=$(df -k "$X9" | awk 'NR==2{print $4}')
  need_kb=$(( size / 1024 + ENCODE_RESERVE_KB ))
  if [ -n "${avail_kb:-}" ] && [ "$avail_kb" -lt "$need_kb" ]; then
    echo "  SKIPPING $folder - only $((avail_kb/1048576)) GiB free, need $((need_kb/1048576)) GiB (source + $((ENCODE_RESERVE_KB/1048576)) GiB encode reserve)"
    continue
  fi
  # Pull over SSH, not SMB. Benchmarked 2026-08-17: SSH cat 18 MB/s vs SMB cp 9 MB/s.
  # .ssh-xfer.sh stages to .partial and renames only on a byte-count match, so a
  # half-arrived film can never be picked up by the encoder as if it were complete.
  # `< /dev/null` IS THE FIX FOR "one pull per run" (2026-09-07). This loop
  # reads $PICKS on stdin, and .ssh-xfer.sh runs `ssh ... cat` with no `-n`:
  # ssh inherits that stdin and drains the remaining picks into the remote
  # side, so `read` found nothing after the first title and every run ended
  # one pull in -- "need 12 more" pulled Goosebumps and stopped, and the
  # queue sat at 2 of 10 for an hour while the operator asked why.
  if "/Volumes/Crucial X9/4K Movies/.ssh-xfer.sh" pull "$path" "$STAGE/$folder" < /dev/null; then
    echo "  staged OK — library original left in place"
    # One more file downloaded and ready to encode. Counted on the LANDING,
    # never the pick: a failed transfer is cleaned up below and was never a
    # file anyone can encode.
    if [ -n "$BUDGET" ]; then
      DONE_DL=$((DONE_DL + 1)); printf '%s\n' "$DONE_DL" > "$SMELTR_HOME/downloads_done"
      echo "  BUDGET: $DONE_DL of $BUDGET downloads"
      if [ "$DONE_DL" -ge "$BUDGET" ]; then
        echo "  BUDGET REACHED: $DONE_DL downloads - no more pulls until download_budget is raised or cleared"
        break
      fi
    fi
  else
    echo "  TRANSFER FAILED — cleaning up $folder"
    rm -rf -- "${STAGE:?}/${folder:?}"
  fi
done < "$PICKS"
