#!/usr/bin/env bash
# Nightly off-box backup of the home stack.
#
# Copies every data volume of the compose project except model weights and
# download caches (chain log, job generator / miner / validator wallets and keys,
# payer blocklist, reward ledger, spot-check traces, tracker state), plus .env.
# SQLite files go through SQLite's backup API and gzip files are read to the
# end, so a file caught mid-write is retried instead of saved torn.
#
# The bundle is encrypted on this box to a public key (BACKUP_PUBKEY). The
# private key never comes here: restoring needs it (docs/VPS.md "Backups").
#
# Settings, from .env next to this script:
#   BACKUP_PUBKEY   armored public key file (default: backup-pubkey.asc here)
#   BACKUP_DEST     user@host reached with `tailscale ssh`, e.g. haruhi@backuphost
#   BACKUP_DIR      directory on BACKUP_DEST (default: haruhi-backups)
#                   "none" keeps the bundles here only, for a machine that
#                   can't reach another; let that other one fetch them:
#   BACKUP_PULL     user@host:directory, optional: also copy that machine's
#                   bundles here, to ~/<directory>. Fails if its newest is
#                   older than 26 hours, so a backup that stopped is noticed.
#   BACKUP_KEEP     bundles kept, here and there (default: 14)
#   BACKUP_PROJECT, BACKUP_IMAGE, BACKUP_LOCAL_DIR
#                   compose project (also the bundles' name), an image with
#                   python, and the local directory. Bundles of two projects
#                   must not share a directory: each prunes haruhi-*.
#   NTFY_TOPIC      optional: failures are pushed here (deploy/home/notify.sh)
#
# Run by haruhi-backup.timer; by hand: ./backup.sh
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
cd "$HERE"
envval() { sed -n "s/^$1=//p" .env 2>/dev/null | tail -1 | sed 's/^["'\'']//; s/["'\'']$//'; }

PUBKEY="$(envval BACKUP_PUBKEY)"; PUBKEY="${PUBKEY:-$HERE/backup-pubkey.asc}"
DEST="$(envval BACKUP_DEST)"
DIR="$(envval BACKUP_DIR)"; DIR="${DIR:-haruhi-backups}"
KEEP="$(envval BACKUP_KEEP)"; KEEP="${KEEP:-14}"
PULL="$(envval BACKUP_PULL)"
PROJECT="${COMPOSE_PROJECT_NAME:-$(envval BACKUP_PROJECT)}"; PROJECT="${PROJECT:-haruhi}"   # `name:` in docker-compose.yml
IMAGE="${BACKUP_IMAGE:-$(envval BACKUP_IMAGE)}"; IMAGE="${IMAGE:-haruhi-node:local}"
LOCAL="${BACKUP_LOCAL_DIR:-$(envval BACKUP_LOCAL_DIR)}"; LOCAL="${LOCAL:-$HOME/haruhi-backups}"

fail() {
  echo "backup failed: $*" >&2
  "$HERE/notify.sh" "Backup failed" "$*" high || true
  exit 1
}
trap 'fail "line $LINENO: $BASH_COMMAND"' ERR

[ -f "$PUBKEY" ] || fail "no public key at $PUBKEY"
[ -n "$DEST" ] || fail "BACKUP_DEST is not set in .env"

STAGE="$(mktemp -d)"
GNUPGHOME="$(mktemp -d)"; export GNUPGHOME
trap 'rm -rf "$STAGE" "$GNUPGHOME"' EXIT

# Mount every project volume read-only and copy what matters.
mounts=()
for v in $(docker volume ls -q --filter "name=^${PROJECT}_"); do
  mounts+=(-v "$v:/in/${v#"${PROJECT}_"}:ro")
done
[ ${#mounts[@]} -gt 0 ] || fail "no volumes named ${PROJECT}_*"

docker run --rm --network none --user 0 "${mounts[@]}" -v "$STAGE:/out" \
  --entrypoint python "$IMAGE" -c '
import gzip, os, shutil, sqlite3, sys, time
SKIP_DIRS = {"models", "hf", ".cache"}
def copy(src, dst):
    for attempt in range(5):
        if src.endswith(".db"):
            s = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
            d = sqlite3.connect(dst)
            s.backup(d); d.close(); s.close()
            return
        shutil.copy2(src, dst)
        if not dst.endswith(".gz"):
            return
        try:
            with gzip.open(dst) as f:
                while f.read(1 << 20):
                    pass
            return
        except (OSError, EOFError):
            time.sleep(2)
    sys.exit(f"could not get a whole copy of {src}")
n = 0
for root, dirs, files in os.walk("/in"):
    dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
    for name in files:
        src = os.path.join(root, name)
        dst = "/out/volumes" + src[len("/in"):]
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        copy(src, dst)
        n += 1
print(f"{n} files copied")
'
docker run --rm --network none --user 0 -v "$STAGE:/out" --entrypoint chown "$IMAGE" -R "$(id -u):$(id -g)" /out
cp .env "$STAGE/env"
(cd "$STAGE" && find . -type f ! -name SHA256SUMS -print0 | sort -z | xargs -0 sha256sum > SHA256SUMS)

name="$PROJECT-$(date -u +%Y%m%dT%H%M%SZ).tar.gz.gpg"
mkdir -p "$LOCAL"; chmod 700 "$LOCAL"
gpg --batch --quiet --import "$PUBKEY"
tar -C "$STAGE" -czf - . \
  | gpg --batch --yes --quiet --trust-model always --recipient-file "$PUBKEY" --encrypt -o "$LOCAL/$name"
sum="$(sha256sum "$LOCAL/$name" | cut -d' ' -f1)"

# Off the box: upload under a temporary name, check the hash, then rename.
if [ "$DEST" != none ]; then
  tailscale ssh "$DEST" "mkdir -p '$DIR' && cat > '$DIR/.$name.part'" < "$LOCAL/$name"
  remote="$(tailscale ssh "$DEST" "sha256sum '$DIR/.$name.part'" | cut -d' ' -f1)"
  [ "$remote" = "$sum" ] || fail "upload hash mismatch for $name"
  tailscale ssh "$DEST" "mv '$DIR/.$name.part' '$DIR/$name' && cd '$DIR' && ls -1t haruhi-*.tar.gz.gpg | tail -n +$((KEEP + 1)) | xargs -r rm --"
fi
(cd "$LOCAL" && ls -1t haruhi-*.tar.gz.gpg | tail -n +$((KEEP + 1)) | xargs -r rm --)

if [ -n "$PULL" ]; then
  from="${PULL%%:*}"; dir="${PULL#*:}"; to="$HOME/$dir"
  mkdir -p "$to"; chmod 700 "$to"
  there="$(tailscale ssh "$from" "cd '$dir' && ls -1 haruhi-*.tar.gz.gpg | sort | tail -n $KEEP | xargs sha256sum" </dev/null)"
  while read -r want f; do
    [[ "$f" =~ ^haruhi-[a-z-]*[0-9]{8}T[0-9]{6}Z\.tar\.gz\.gpg$ ]] || fail "odd bundle name from the other machine"
    if [ ! -f "$to/$f" ]; then
      tailscale ssh "$from" "cat '$dir/$f'" </dev/null > "$to/.$f.part"
      [ "$(sha256sum "$to/.$f.part" | cut -d' ' -f1)" = "$want" ] || fail "fetch hash mismatch for $f"
      mv "$to/.$f.part" "$to/$f"
    fi
  done <<< "$there"
  (cd "$to" && ls -1 haruhi-*.tar.gz.gpg | sort -r | tail -n +$((KEEP + 1)) | xargs -r rm --)
  newest="$(cd "$to" && ls -1 haruhi-*.tar.gz.gpg | sort | tail -1)"
  [[ "$newest" > "${newest%-*}-$(date -u -d '26 hours ago' +%Y%m%dT%H%M%SZ)" ]] || fail "the other machine's newest bundle is old: $newest"
  echo "fetched copies: newest $newest"
fi

date -u +%s > "$LOCAL/last-success"
echo "backup ok: $name ($(du -h "$LOCAL/$name" | cut -f1), sha256 $sum) -> $DEST:$DIR"
