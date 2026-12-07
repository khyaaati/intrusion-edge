#!/usr/bin/env bash
# Register this Raspberry Pi as an AWS IoT "thing" (≈ Azure IoT Hub device identity):
#   thing + X.509 certificate/private key + least-privilege IoT policy, and print the ATS endpoint.
# Idempotent: re-running reuses the thing/policy and only creates a certificate if certs/ is empty.
# Usage: scripts/provision_iot.sh [thing-name]     (requires AWS CLI credentials)
set -euo pipefail
cd "$(dirname "$0")/.."

THING=${1:-rpi5-cam-01}
POLICY=intrusion-edge-${THING}
REGION=$(aws configure get region || echo us-east-1)
ACCOUNT=$(aws sts get-caller-identity --query Account --output text)
ARN_PREFIX="arn:aws:iot:${REGION}:${ACCOUNT}"

mkdir -p certs && chmod 700 certs

aws iot describe-thing --thing-name "$THING" >/dev/null 2>&1 \
  || aws iot create-thing --thing-name "$THING" >/dev/null
echo "thing: $THING"

# Least privilege: connect only as this thing, publish only its events + shadow, read only its shadow.
cat > certs/policy.json <<EOF
{
  "Version": "2012-10-17",
  "Statement": [
    {"Effect": "Allow", "Action": "iot:Connect",
     "Resource": "${ARN_PREFIX}:client/${THING}"},
    {"Effect": "Allow", "Action": "iot:Publish",
     "Resource": ["${ARN_PREFIX}:topic/intrusion/${THING}/*",
                  "${ARN_PREFIX}:topic/\$aws/things/${THING}/shadow/*"]},
    {"Effect": "Allow", "Action": "iot:Subscribe",
     "Resource": "${ARN_PREFIX}:topicfilter/\$aws/things/${THING}/shadow/*"},
    {"Effect": "Allow", "Action": "iot:Receive",
     "Resource": "${ARN_PREFIX}:topic/\$aws/things/${THING}/shadow/*"}
  ]
}
EOF
if aws iot get-policy --policy-name "$POLICY" >/dev/null 2>&1; then
  # keep the policy current; IoT keeps max 5 versions, so drop non-default ones first
  for v in $(aws iot list-policy-versions --policy-name "$POLICY" \
              --query 'policyVersions[?!isDefaultVersion].versionId' --output text); do
    aws iot delete-policy-version --policy-name "$POLICY" --policy-version-id "$v"
  done
  aws iot create-policy-version --policy-name "$POLICY" \
    --policy-document file://certs/policy.json --set-as-default >/dev/null
else
  aws iot create-policy --policy-name "$POLICY" --policy-document file://certs/policy.json >/dev/null
fi
echo "policy: $POLICY"

if [[ ! -s certs/device.pem.crt ]]; then
  CERT_ARN=$(aws iot create-keys-and-certificate --set-as-active \
    --certificate-pem-outfile certs/device.pem.crt \
    --private-key-outfile certs/private.pem.key \
    --query certificateArn --output text)
  echo "$CERT_ARN" > certs/certificate.arn
  chmod 600 certs/private.pem.key
  echo "certificate: created"
else
  CERT_ARN=$(cat certs/certificate.arn)
  echo "certificate: reusing existing"
fi
aws iot attach-policy --policy-name "$POLICY" --target "$CERT_ARN"
aws iot attach-thing-principal --thing-name "$THING" --principal "$CERT_ARN"

[[ -s certs/AmazonRootCA1.pem ]] || curl -fsSL https://www.amazontrust.com/repository/AmazonRootCA1.pem -o certs/AmazonRootCA1.pem

ENDPOINT=$(aws iot describe-endpoint --endpoint-type iot:Data-ATS --query endpointAddress --output text)
echo "endpoint: $ENDPOINT"
echo
echo "Put these into config.local.json:  \"device_id\": \"$THING\", \"iot_endpoint\": \"$ENDPOINT\""
