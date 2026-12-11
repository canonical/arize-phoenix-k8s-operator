#!/bin/bash
# Copyright 2026 Canonical
# See LICENSE file for licensing details.
#
# Imports a .rock (OCI archive) into a container registry, defaulting to the
# MicroK8s built-in registry (localhost:32000). Only skopeo is required — it is
# shipped with the Rockcraft snap (`sudo snap alias rockcraft.skopeo skopeo`).
#
# Usage: import_rock.sh <rock> <image-name> <version> [registry]

set -euo pipefail

ROCK_FILE=${1:?usage: import_rock.sh <rock> <image-name> <version> [registry]}
IMAGE_NAME=${2:?usage: import_rock.sh <rock> <image-name> <version> [registry]}
VERSION=${3:?usage: import_rock.sh <rock> <image-name> <version> [registry]}
REGISTRY=${4:-localhost:32000}

if [[ ! -f "$ROCK_FILE" ]]; then
    echo "Error: rock file not found at $ROCK_FILE" >&2
    exit 1
fi

if ! command -v skopeo >/dev/null; then
    echo "Error: skopeo not found; enable it with: sudo snap alias rockcraft.skopeo skopeo" >&2
    exit 1
fi

echo "Importing $ROCK_FILE into $REGISTRY/$IMAGE_NAME (tags: $VERSION, latest)..."

for TAG in "$VERSION" latest; do
    skopeo copy \
        --insecure-policy \
        --dest-tls-verify=false \
        "oci-archive:$ROCK_FILE" \
        "docker://$REGISTRY/$IMAGE_NAME:$TAG"
done

echo "Done: $REGISTRY/$IMAGE_NAME:$VERSION"
