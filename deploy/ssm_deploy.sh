#!/usr/bin/env bash
set -Eeuo pipefail

: "${AWS_REGION:?AWS_REGION is required}"
: "${ECR_IMAGE:?ECR_IMAGE is required}"
: "${BAZE_SSM_PARAMETER:?BAZE_SSM_PARAMETER is required}"

mapfile -t CANDIDATES < <(
  docker ps --filter 'label=com.docker.compose.project' \
    --format '{{.Names}}|{{.Label "com.docker.compose.service"}}' |
    awk -F '|' 'tolower($2) ~ /(commerce|backend|api)/ && tolower($2) !~ /(ai|mysql)/'
)
if [ "${#CANDIDATES[@]}" -ne 1 ]; then
  echo "Expected exactly one running backend Compose service; found ${#CANDIDATES[@]}."
  printf '%s\n' "${CANDIDATES[@]}"
  exit 1
fi

API="${CANDIDATES[0]%%|*}"
BACKEND_SERVICE="${CANDIDATES[0]#*|}"
label() {
  docker inspect "$API" --format "{{index .Config.Labels \"$1\"}}"
}
PROJECT="$(label com.docker.compose.project)"
DIR="$(label com.docker.compose.project.working_dir)"
FILES="$(label com.docker.compose.project.config_files)"
if [ -z "$PROJECT" ] || [ -z "$DIR" ] || [ -z "$FILES" ] || [ "$FILES" = "<no value>" ]; then
  echo "Could not read Compose project metadata from $API"
  exit 1
fi

cd "$DIR"
[ -f .env ] || { echo "Missing $DIR/.env"; exit 1; }
mkdir -p backups
chmod 700 backups
if [ ! -f backups/.env.bak-ai-autodeploy ]; then
  cp .env backups/.env.bak-ai-autodeploy
  chmod 600 backups/.env.bak-ai-autodeploy
fi

BAZE_API_KEY="$(aws ssm get-parameter \
  --region "$AWS_REGION" \
  --name "$BAZE_SSM_PARAMETER" \
  --with-decryption \
  --query 'Parameter.Value' \
  --output text)"
[ -n "$BAZE_API_KEY" ] || { echo "BAZE_API_KEY parameter is empty"; exit 1; }
export BAZE_API_KEY ECR_IMAGE BACKEND_SERVICE

python3 - "$DIR/.env" <<'PY'
import os, pathlib, sys, tempfile
path = pathlib.Path(sys.argv[1])
key, image = os.environ["BAZE_API_KEY"], os.environ["ECR_IMAGE"]
if "\n" in key or "\r" in key:
    raise SystemExit("BAZE_API_KEY contains a line break")
lines = [line for line in path.read_text().splitlines()
         if not line.startswith(("BAZE_API_KEY=", "AI_IMAGE="))]
lines.extend((f"BAZE_API_KEY={key}", f"AI_IMAGE={image}"))
fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".env.ai.")
with os.fdopen(fd, "w") as stream:
    stream.write("\n".join(lines) + "\n")
os.chmod(temporary, 0o600)
os.replace(temporary, path)
PY
chmod 600 .env

# This AI app serves / and has no /health endpoint.
python3 - "$DIR/compose.ai.yml" <<'PY'
import os, pathlib, sys
backend = os.environ["BACKEND_SERVICE"]
compose = f"""services:
  ai-server:
    image: ${{AI_IMAGE:?AI_IMAGE is required}}
    restart: unless-stopped
    environment:
      BAZE_API_KEY: ${{BAZE_API_KEY:?BAZE_API_KEY is required}}
      TEXT_MODEL: ${{TEXT_MODEL:-gemini-3.8-flash}}
      IMAGE_MODEL: ${{IMAGE_MODEL:-gemini-nano-banana-2.1}}
      IMAGE_STYLE: ${{IMAGE_STYLE:-clay_real}}
    expose:
      - "8000"
    volumes:
      - ai_outputs:/app/outputs
    healthcheck:
      test: ["CMD", "python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/', timeout=3)"]
      interval: 30s
      timeout: 5s
      start_period: 30s
      retries: 3
  {backend}:
    environment:
      AI_ENABLED: "true"
      AI_BASE_URL: "http://ai-server:8000"
      AI_INTERNAL_TOKEN: ${{AI_INTERNAL_TOKEN:?AI_INTERNAL_TOKEN is required}}
volumes:
  ai_outputs:
    name: zaone-ai-outputs
"""
pathlib.Path(sys.argv[1]).write_text(compose)
PY

IFS=',' read -r -a CONFIG_FILES <<< "$FILES"
FARGS=()
for file in "${CONFIG_FILES[@]}"; do
  FARGS+=(-f "$file")
done

ECR_REGISTRY="${ECR_IMAGE%%/*}"
aws ecr get-login-password --region "$AWS_REGION" | docker login --username AWS --password-stdin "$ECR_REGISTRY"
docker compose -p "$PROJECT" "${FARGS[@]}" -f "$DIR/compose.ai.yml" pull ai-server
docker compose -p "$PROJECT" "${FARGS[@]}" -f "$DIR/compose.ai.yml" up \
  -d --no-deps --force-recreate ai-server

CID="$(docker compose -p "$PROJECT" "${FARGS[@]}" -f "$DIR/compose.ai.yml" ps -q ai-server)"
for _ in $(seq 1 60); do
  STATUS="$(docker inspect "$CID" --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' 2>/dev/null || true)"
  [ "$STATUS" = "healthy" ] && break
  [ "$STATUS" = "unhealthy" ] && { echo "AI container health check failed"; exit 1; }
  sleep 5
done
[ "$STATUS" = "healthy" ] || { echo "AI container did not become healthy (status=$STATUS)"; exit 1; }

docker exec "$CID" python -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8000/').status)"
echo "AI image deployed: $ECR_IMAGE"
