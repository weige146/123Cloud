#!/bin/sh
# If an egress-proxy CA is mounted at $EGRESS_CA_FILE (default
# /run/egress-ca.pem), trust it in addition to the public roots. This is
# needed on hosts whose outbound traffic goes through a TLS-intercepting
# proxy; on a normal server the file is absent and this is a no-op.
set -e

CA_FILE="${EGRESS_CA_FILE:-/run/egress-ca.pem}"
if [ -f "$CA_FILE" ]; then
    CERTIFI_BUNDLE="$(python -c 'import certifi; print(certifi.where())' 2>/dev/null || true)"
    if [ -n "$CERTIFI_BUNDLE" ] && [ -w "$CERTIFI_BUNDLE" ]; then
        cat "$CA_FILE" >> "$CERTIFI_BUNDLE"
    fi
    if [ -n "$CERTIFI_BUNDLE" ] && [ -f "$CERTIFI_BUNDLE" ]; then
        COMBINED=/tmp/ca-bundle.pem
        cat "$CERTIFI_BUNDLE" "$CA_FILE" > "$COMBINED" 2>/dev/null || COMBINED="$CA_FILE"
        export SSL_CERT_FILE="$COMBINED"
        export REQUESTS_CA_BUNDLE="$COMBINED"
    fi
fi

exec "$@"
