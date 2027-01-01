#!/bin/sh
set -e

# Bootstrap the SeaweedFS S3 store for local dev (analogue of the old MinIO
# setup.sh). Creates the `lectern` bucket via the S3 API. Anonymous read for
# branding/ assets is granted by the `anonymous` identity in the S3 config
# Compose renders for the dev gateway (top-level `configs` in compose.yaml),
# so no bucket policy step is needed here.

ENDPOINT="http://seaweedfs:8333"
BUCKET="${S3_BUCKET:-lectern}"
# Compose requires both (no weak default is shipped); fail loudly if this
# script is ever run outside Compose without them.
: "${S3_ACCESS_KEY:?S3_ACCESS_KEY must be set (see .env.example)}"
: "${S3_SECRET_KEY:?S3_SECRET_KEY must be set (see .env.example)}"
export AWS_ACCESS_KEY_ID="$S3_ACCESS_KEY"
export AWS_SECRET_ACCESS_KEY="$S3_SECRET_KEY"
export AWS_DEFAULT_REGION="${S3_REGION:-us-east-1}"

# Wait for the S3 gateway to accept requests.
echo "Waiting for SeaweedFS S3 gateway at ${ENDPOINT} ..."
i=0
until aws --endpoint-url "$ENDPOINT" s3 ls >/dev/null 2>&1; do
  i=$((i + 1))
  if [ "$i" -gt 60 ]; then
    echo "SeaweedFS S3 gateway did not become ready in time." >&2
    exit 1
  fi
  sleep 2
done

# Create the bucket if it does not already exist.
if aws --endpoint-url "$ENDPOINT" s3 ls "s3://${BUCKET}" >/dev/null 2>&1; then
  echo "Bucket ${BUCKET} already exists."
else
  aws --endpoint-url "$ENDPOINT" s3 mb "s3://${BUCKET}"
  echo "Created bucket ${BUCKET}."
fi

echo "SeaweedFS setup successful."
