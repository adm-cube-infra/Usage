#!/usr/bin/env bash
set -euo pipefail
[[ $VERSION =~ ^v[0-9]+[.][0-9]+[.][0-9]+(-rc[.][0-9]+)?$ ]] || { echo 'Invalid release tag' >&2; exit 1; }
[[ $GITHUB_SHA =~ ^[0-9a-f]{40}$ ]]
[[ $GITHUB_REF == refs/heads/cube-main ]]
mode=$1
arch=${2:-}
case "$mode" in
  check) exit 0 ;;
  build|push) [[ $(docker version --format '{{.Server.Arch}}') == "$arch" ]] ;;
  publish) ;;
  *) exit 2 ;;
esac
if [[ $mode != build ]]; then
  printf '%s' "$GHCR_TOKEN" | docker login ghcr.io -u "$GITHUB_ACTOR" --password-stdin
  unset GHCR_TOKEN
  trap 'docker logout ghcr.io >/dev/null' EXIT
fi
refs=()
for name in $IMAGES; do
  image="ghcr.io/adm-cube-infra/$name"
  local="$name:build"
  case "$mode" in
    build)
      flags=(--load --provenance=false --platform "linux/$arch" -t "$local"
        --label "org.opencontainers.image.source=https://github.com/$GITHUB_REPOSITORY"
        --label "org.opencontainers.image.version=$VERSION"
        --label "org.opencontainers.image.revision=$GITHUB_SHA")
      docker buildx build "${flags[@]}" .
      docker run --rm --network none "$local" python -c 'import adm_accounting.web'
      ;;
    push)
      tag="$image:build-$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT-$arch"
      docker tag "$local" "$tag"
      docker push "$tag"
      digest=$(docker image inspect --format '{{range .RepoDigests}}{{println .}}{{end}}' "$tag" | grep -F "$image@" | head -1)
      [[ ${digest#*@} =~ ^sha256:[a-f0-9]{64}$ ]]
      refs+=("$digest")
      ;;
    publish)
      sources=()
      for group in "$AMD" "$ARM"; do
        ref=$(tr ' ' '\n' <<<"$group" | grep -F "$image@")
        [[ ${ref#*@} =~ ^sha256:[a-f0-9]{64}$ && ${ref%@*} == "$image" ]]
        sources+=("$ref")
      done
      tag="$image:$VERSION"
      if docker buildx imagetools inspect "$tag" >/dev/null 2>inspect.err; then
        echo "Tag already published: $tag" >&2
        exit 1
      else
        grep -Ei 'manifest unknown|not found|404' inspect.err || { cat inspect.err; exit 1; }
      fi
      docker buildx imagetools create -t "$tag" -t "$image:sha-$GITHUB_SHA" "${sources[@]}"
      docker buildx imagetools inspect --raw "$tag" >index.json
      jq -e '([.manifests[].platform | .os + "/" + .architecture] | sort) == ["linux/amd64","linux/arm64"]' index.json
      for ref in "${sources[@]}"; do jq -e --arg d "${ref#*@}" 'any(.manifests[]; .digest == $d)' index.json; done
      digest=$(docker buildx imagetools inspect "$tag" | awk '/^Digest:/{print $2;exit}')
      [[ $digest =~ ^sha256:[a-f0-9]{64}$ ]]
      echo "$tag@$digest ($GITHUB_SHA)" | tee -a "$GITHUB_STEP_SUMMARY"
      ;;
  esac
done
if [[ $mode == push ]]; then echo "$arch=${refs[*]}" >>"$GITHUB_OUTPUT"; fi
