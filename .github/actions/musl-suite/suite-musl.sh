#!/usr/bin/env bash
# Runs one binding's test suite on Alpine against the musl library build-musl.sh produced.
#
#   suite-musl.sh <binding> <crate> <rid> <repo-root> <musl-lib-dir>
#
# <binding> is one of: csharp, go, java, java-jni, node, python, ruby. <rid> is linux-musl-x64 or linux-musl-arm64 and has to match
# the container's architecture (DOCKER_PLATFORM overrides the host's, as in build-musl.sh).
# The csharp suite reads CSHARP_TEST_PROJECT, CSHARP_RUNTIMES_DIR and CSHARP_AOT_PROJECT, plus
# two optional ones for a multi-targeted project: CSHARP_AOT_FRAMEWORKS (space-separated TFMs,
# one `-f` AOT publish and run each; empty keeps the single publish) and CSHARP_EXTRA_RUNTIME
# (a runtime channel such as 10.0, copied from its runtime image into the SDK image so
# `dotnet test` can run the older target frameworks; empty adds none).
# The java-jni suite reads JDK_FLOOR_VERSION (the floor JDK's Temurin major) and needs the
# JNI shim, lib<crate>_jni.so, beside the core in <musl-lib-dir>.
# SUITE_IMAGE overrides the binding's default image, which is how the same suite runs a
# second time on the oldest runtime the binding claims: `ruby:3.3-alpine` beside
# `ruby:4.0-alpine`, `python:3.11-alpine` beside `python:3.14-alpine`. A floor nothing runs is
# a floor nobody knows is true, and the Alpine images exist for every version, so this job
# is where the floors get tested as well as musl.
#
# Every suite follows the same three rules, each of which is there because the obvious
# alternative was tried:
#
#  * The repo is mounted read-only and the binding's directory is copied into the container.
#    Docker runs as root; a read-write mount leaves root-owned vendor/, build/ and lock files
#    in the caller's checkout.
#  * The glibc libraries the tree carries for this architecture are removed from the copy
#    before the musl one is placed. A binding that resolved the wrong RID would otherwise
#    find a file, fail in dlopen, and report a load error instead of the real mistake.
#  * Each image is the language's own official `*-alpine` image, not a bare Alpine with the
#    runtime installed from apk: it is what a consumer's Dockerfile starts FROM.
set -euo pipefail

usage='usage: suite-musl.sh <binding> <crate> <rid> <repo-root> <musl-lib-dir>'
binding=${1:?$usage}
crate=${2:?$usage}
rid=${3:?$usage}
repo_root=$(cd "${4:?$usage}" && pwd)
# Go's translated core loads no library, so its suite takes an empty (or absent) <musl-lib-dir>;
# every other binding needs the core build-musl.sh put there.
lib_dir=${5:?$usage}
[ "$binding" = go ] && mkdir -p "$lib_dir"
[ "$binding" = go ] || [ -f "$lib_dir/lib$crate.so" ] || { echo "::error::no $lib_dir/lib$crate.so — run build-musl.sh first"; exit 1; }
lib_dir=$(cd "$lib_dir" && pwd)

platform_args=()
[ -n "${DOCKER_PLATFORM:-}" ] && platform_args=(--platform "$DOCKER_PLATFORM")

# $1 image, $2 script. The script sees /src (the repo, read-only), /musl (the library),
# $CRATE and $RID, and starts with a /work that already holds rust/Cargo.toml and corpus/ —
# the two things outside a binding's own directory its tests read. A suite that needs more
# of the caller's environment inside the container names it in extra_env first.
# /companion.sh (companion_container.sh) gives a branch the pinned companion, when
# fetch-companions wrote .companions/env: the override rewritten with /work paths, and its
# origin proven inside the container.
companion_sh=$(cd "$(dirname "${BASH_SOURCE[0]}")/../../scripts" && pwd)/companion_container.sh
# The Forge's scripts themselves, for a branch whose image has an interpreter to run them
# (Python's companion_python, and Node's or Bun's companion_npm, at /forge).
forge_scripts=$(dirname "$companion_sh")
extra_env=()
extra_mounts=()
in_alpine() {
  docker run --rm "${platform_args[@]}" \
    -v "$repo_root:/src:ro" -v "$lib_dir:/musl:ro" -v "$companion_sh:/companion.sh:ro" "${extra_mounts[@]}" \
    -e CRATE="$crate" -e RID="$rid" "${extra_env[@]}" \
    "$1" sh -euc '
      mkdir -p /work/rust
      cp /src/rust/Cargo.toml /work/rust/
      if [ -d /src/corpus ]; then cp -r /src/corpus /work/corpus; fi
      '"$2"
}

case "$binding" in
  # The suite, then the Native AOT smoke test published for this RID and run — the same two
  # receipts the five-leg job takes, on the RID .NET itself selects on Alpine. The library
  # goes where the NuGet package puts it (runtimes/{rid}/native/), so this is the layout a
  # consumer's restore produces. The `-aot` image variant carries clang and the linker the
  # AOT compiler needs; the plain `-alpine` one runs `dotnet test` and stops there.
  #
  # The publish log goes to a file, not through `tee`: this is plain sh, which has no
  # pipefail, and a pipe would report tee's exit status and hide a failed publish.
  #
  # A pinned companion (.companions/env): the copied projects already require the pin's exact
  # version (the host rewrote them); companion_csharp copies the feed the host packed and writes
  # /work/nuget.config for it, then restores and proves the global packages folder's copy came
  # from that feed with the packed bytes, before the suite and before each Native AOT publish.
  csharp)
    : "${CSHARP_TEST_PROJECT:?the C# suite needs CSHARP_TEST_PROJECT}" "${CSHARP_RUNTIMES_DIR:?the C# suite needs CSHARP_RUNTIMES_DIR}"
    extra_env=(-e TEST_PROJECT="$CSHARP_TEST_PROJECT" -e RUNTIMES_DIR="$CSHARP_RUNTIMES_DIR" -e AOT_PROJECT="${CSHARP_AOT_PROJECT:-}" -e AOT_FRAMEWORKS="${CSHARP_AOT_FRAMEWORKS:-}")
    # An older target framework's runtime: the SDK image carries only its own, and Alpine has
    # no apt-style second install, so the runtime image's shared framework is copied out on
    # the host and mounted in.
    if [ -n "${CSHARP_EXTRA_RUNTIME:-}" ]; then
      runtime_tmp=$(mktemp -d)
      cid=
      trap 'rm -rf "$runtime_tmp"; [ -z "$cid" ] || docker rm "$cid" >/dev/null 2>&1 || true' EXIT
      cid=$(docker create "${platform_args[@]}" "mcr.microsoft.com/dotnet/runtime:${CSHARP_EXTRA_RUNTIME}-alpine")
      docker cp "$cid:/usr/share/dotnet/shared/Microsoft.NETCore.App/." "$runtime_tmp/"
      docker rm "$cid" >/dev/null
      cid=
      extra_mounts=(-v "$runtime_tmp:/extra-runtime:ro")
    fi
    in_alpine "${SUITE_IMAGE:-mcr.microsoft.com/dotnet/sdk:11.0-alpine-aot}" '
      (cd /src && tar --exclude=bin --exclude=obj --exclude=runtimes --exclude=TestResults \
          --exclude=BenchmarkDotNet.Artifacts -cf - csharp global.json LICENSE) | tar -C /work -xf -
      . /companion.sh
      companion_csharp /src /work wire
      cd /work
      mkdir -p "$RUNTIMES_DIR/$RID/native"
      cp "/musl/lib$CRATE.so" "$RUNTIMES_DIR/$RID/native/"
      echo "== .NET SDK $(dotnet --version), Alpine $(cat /etc/alpine-release), $RID"
      if [ -d /extra-runtime ]; then
        cp -a /extra-runtime/. /usr/share/dotnet/shared/Microsoft.NETCore.App/
      fi
      # An absolute project path: a multi-targeted project fails to load a relative one
      # (the path is re-resolved against the project directory and doubles).
      companion_csharp /src /work origin "/work/$TEST_PROJECT"
      dotnet test --project "/work/$TEST_PROJECT" -c Release
      if [ -n "$AOT_PROJECT" ]; then
        # No frameworks named: today'"'"'s single publish into aot-out.
        for tfm in ${AOT_FRAMEWORKS:--}; do
          if [ "$tfm" = "-" ]; then out=/work/aot-out; set --; else out="/work/aot-out/$tfm"; set -- -f "$tfm"; fi
          companion_csharp /src /work origin "$AOT_PROJECT" -r "$RID" -p:PublishAot=true
          dotnet publish "$AOT_PROJECT" -c Release -r "$RID" -p:PublishAot=true "$@" -o "$out" \
            > /tmp/aot.log 2>&1 || { cat /tmp/aot.log; echo "::error::Native AOT publish failed for $RID $tfm"; exit 1; }
          cat /tmp/aot.log
          if grep -nE "warning (IL|AOT)[0-9]{4}" /tmp/aot.log; then
            echo "::error::Native AOT publish emitted trim/AOT warnings on $RID"; exit 1
          fi
          # Where the package has a static library for this RID the core is linked into
          # the executable, and the shared library must not have been published beside it.
          if ls "$(dirname "$RUNTIMES_DIR")/staticlibs/$RID"/* >/dev/null 2>&1; then
            if ls "$out" | grep -E "^lib$CRATE\.so$"; then
              echo "::error::lib$CRATE.so was published beside an executable that should have it linked in"; exit 1
            fi
            echo "core linked into the executable: no lib$CRATE.so in the publish output"
          fi
          "$out/$(basename "$AOT_PROJECT" .csproj)"
        done
      fi
    '
    ;;

  # The suite, with CGO_ENABLED=0 and no C toolchain in the image: the core is committed Go
  # source, so nothing links and no archive is staged. What the run proves on musl is the
  # binding's own OS random source and its CPU-feature read, on the floor Go the image names.
  # The copied go.mod carries the host's replace of a pinned companion, a host path that is
  # not here: companion_go replaces it with the /work copy, and proves it, before the suite.
  go)
    in_alpine "${SUITE_IMAGE:-golang:1.26-alpine}" '
      cp -r /src/go /work/go
      . /companion.sh
      companion_go /src /work /work/go
      cd /work/go
      CGO_ENABLED=0 go test -count=1 ./...
    '
    ;;

  # The FFM suite, then the smoke program on a plain JVM. Only the musl library is on the
  # classpath, so a suite that passes means the musl library is what loaded.
  #
  # A pinned companion (.companions/env): companion_java copies the job-local Maven repository
  # the host published the pin into and installs the init script with the container's own
  # companions.properties for it, and before the suite proves every copy the suites load
  # (runtimeClasspath, testRuntimeClasspath, each Test and JavaExec task's classpath) is that
  # jar (the init script's companionOrigin, which those tasks depend on as well). The same
  # in the JNI branch below.
  java)
    extra_env=(-v "$forge_scripts:/forge:ro")
    in_alpine "${SUITE_IMAGE:-eclipse-temurin:25-jdk-alpine}" '
      cp -r /src/java /work/java
      cp /src/LICENSE /work/
      . /companion.sh
      companion_java /src /work /forge wire
      cd /work/java
      rm -rf build .gradle aot-smoke-test/build benchmarks/build src/main/resources/native
      mkdir -p "src/main/resources/native/$RID"
      cp "/musl/lib$CRATE.so" "src/main/resources/native/$RID/"
      chmod +x gradlew
      companion_java /src /work /forge origin /work/java
      ./gradlew test :aot-smoke-test:run --console=plain
    '
    ;;

  # The JNI base: both musl libraries on the classpath, then `test` on the image's JDK (25),
  # `testFloor` on the floor JDK and the smoke program. The floor JDK is the one in the
  # eclipse-temurin:<floor>-jdk-alpine image, copied out on the host and visible at
  # /musl/jdk-floor (the read-only library mount), because Gradle is told to use exactly
  # that install and nothing else (auto-detect off), as the other legs are.
  java-jni)
    [ -f "$lib_dir/lib${crate}_jni.so" ] || { echo "::error::no $lib_dir/lib${crate}_jni.so — run build-musl.sh with JNI=true first"; exit 1; }
    : "${JDK_FLOOR_VERSION:?the java-jni suite needs JDK_FLOOR_VERSION}"
    rm -rf "$lib_dir/jdk-floor"
    cid=
    trap 'rm -rf "$lib_dir/jdk-floor"; [ -z "$cid" ] || docker rm "$cid" >/dev/null 2>&1 || true' EXIT
    cid=$(docker create "${platform_args[@]}" "eclipse-temurin:$JDK_FLOOR_VERSION-jdk-alpine")
    docker cp "$cid:/opt/java/openjdk" "$lib_dir/jdk-floor"
    docker rm "$cid" >/dev/null
    cid=
    extra_env=(-v "$forge_scripts:/forge:ro")
    in_alpine "${SUITE_IMAGE:-eclipse-temurin:25-jdk-alpine}" '
      cp -r /src/java /work/java
      cp /src/LICENSE /work/
      . /companion.sh
      companion_java /src /work /forge wire
      cd /work/java
      rm -rf build .gradle aot-smoke-test/build benchmarks/build jni/target src/main/resources/native
      mkdir -p "src/main/resources/native/$RID"
      cp "/musl/lib$CRATE.so" "/musl/lib${CRATE}_jni.so" "src/main/resources/native/$RID/"
      chmod +x gradlew
      companion_java /src /work /forge origin /work/java
      ./gradlew test testFloor checkSuiteParity :aot-smoke-test:run --console=plain \
        -Dorg.gradle.java.installations.paths=/musl/jdk-floor -Dorg.gradle.java.installations.auto-detect=false
    '
    ;;

  # Two containers, because the claim has two halves. The first builds a musllinux wheel
  # the way the release does (maturin, with patchelf so the extension's libgcc_s is bundled
  # into the wheel). The second installs that wheel on a BARE image — no compiler, no libgcc
  # — and runs the suite: that is the consumer's machine, and it is what proves the bundling.
  #
  # SUITE_IMAGE picks the interpreter the suite runs on; the wheel is always built on the
  # default image, since it is abi3 and one build serves every supported Python.
  #
  # A pinned companion (.companions/env): the build container takes the Cargo patch before
  # maturin (companion_cargo), and the suite container installs the pinned musllinux wheel
  # pip chooses for its interpreter, then proves it, before the consumer's wheel, whose
  # requirement the host already rewrote to the pin's version, and proves it again after.
  python)
    wheels=$(mktemp -d)
    trap 'rm -rf "$wheels"' EXIT
    chmod 777 "$wheels"
    extra_env=(-v "$wheels:/wheels")
    in_alpine "python:3.14-alpine" '
      apk add --no-cache build-base curl >/dev/null
      curl --proto "=https" --tlsv1.2 -sSf https://sh.rustup.rs | sh -s -- -y --profile minimal -q
      . "$HOME/.cargo/env"
      pip install -q --root-user-action=ignore "maturin[patchelf]>=1.9,<2.0"
      (cd /src && tar --exclude=target --exclude=.pytest_cache --exclude=__pycache__ \
          --exclude="_native*.so" --exclude="_native*.pyd" -cf - rust python) | tar -C /work -xf -
      . /companion.sh
      companion_cargo /src /work /work/rust
      cd /work/python
      maturin build --release --compatibility musllinux_1_2 --out /wheels
      chmod -R a+rX /wheels
    '
    extra_env=(-v "$wheels:/wheels:ro" -v "$forge_scripts:/forge:ro" -e PIP_ROOT_USER_ACTION=ignore)
    in_alpine "${SUITE_IMAGE:-python:3.14-alpine}" '
      if ls /usr/lib/libgcc_s* >/dev/null 2>&1; then echo "::error::libgcc is installed, so this run proves nothing"; exit 1; fi
      . /companion.sh
      companion_python /src /forge python3 wire
      pip install -q --root-user-action=ignore pytest /wheels/*.whl
      companion_python /src /forge python3 origin
      mkdir /t && cp -r /src/python/tests /t/tests
      if [ -d /work/corpus ]; then cp -r /work/corpus /t/corpus; fi
      mkdir -p /t/rust && cp /work/rust/Cargo.toml /t/rust/
      cd /t
      pytest -q -p no:cacheprovider tests
    '
    ;;

  # Two containers again. The first builds the TypeScript addon in Node's Alpine image (a
  # napi-rs cdylib of its own, path-depending on rust/, so the musl library above is not what
  # it loads) and runs the suite on that Node; SUITE_IMAGE is how the same build and suite run
  # on each older major `engines` admits. The second runs the suite on Bun's Alpine image
  # against that same .node, which is left in <musl-lib-dir> for the job to upload. (Bun's
  # image carries libgcc for Bun itself, so the bare-image proof is the readelf gate's.)
  #
  # `|| exit 1` on the build line: the scripts run under plain `sh -e`, which does not stop on
  # a failure that is not the last command of an && list.
  #
  # The addon links std, so build-musl.sh's two linker facts both apply here: a dynamic CRT
  # (RUSTFLAGS replaces the crate's own .cargo/config.toml rustflags, so -crt-static is
  # repeated) and the static unwinder, without which the .node needs a libgcc_s that neither
  # image ships. The readelf gate is build-musl.sh's. The wrappers are compared with the
  # checkout's after the build: without --js and --dts napi writes its own loader over them.
  # The linker is named outright because napi assumes the aarch64 musl target is a cross-build
  # from x86_64 and asks for aarch64-linux-musl-gcc, which a native arm64 Alpine does not have
  # (measured: "linker `aarch64-linux-musl-gcc` not found"); napi leaves a set one alone. The
  # x86_64 one is set the same way so a napi release that maps that target too changes nothing.
  #
  # A pinned companion (.companions/env): the build container takes the Cargo patch for both
  # workspaces (companion_cargo) and points typescript/'s dependency at the /work copy of the
  # tarball the host packed with this rid's addon (companion_npm wire, which regenerates and
  # proves the lock); after the install, and before the build and the suite, the installed
  # package is proven to be that tarball's. Node's image has no Bun, so it takes the musl build
  # from Bun's latest release, as `oven/bun:alpine` below floats on it. Bun's
  # image installs nothing: companion_npm unpack puts the same tarball into node_modules and
  # proves it, before `bun run test:bun`.
  node)
    addon=$(mktemp -d)
    trap 'rm -rf "$addon"' EXIT
    chmod 777 "$addon"
    extra_env=(-v "$addon:/addon" -v "$forge_scripts:/forge:ro" -e HOST_UID="$(id -u)" -e HOST_GID="$(id -g)")
    in_alpine "${SUITE_IMAGE:-node:${NODE_VERSION:-26}-alpine}" '
      apk add --no-cache build-base curl >/dev/null
      curl --proto "=https" --tlsv1.2 -sSf https://sh.rustup.rs | sh -s -- -y --profile minimal -q
      . "$HOME/.cargo/env"
      echo "== node $(node --version), $(rustc -vV | sed -n "s/^host: //p"), Alpine $(cat /etc/alpine-release), $RID"
      (cd /src && tar --exclude=target --exclude=node_modules --exclude="*.node" -cf - rust typescript) | tar -C /work -xf -
      apk add --no-cache unzip >/dev/null
      case "$(uname -m)" in aarch64) bun_arch=aarch64 ;; *) bun_arch=x64 ;; esac
      curl --proto "=https" --tlsv1.2 -sSfL -o /tmp/bun.zip "https://github.com/oven-sh/bun/releases/latest/download/bun-linux-$bun_arch-musl.zip"
      unzip -q -j /tmp/bun.zip -d /usr/local/bin
      echo "== bun $(bun --version)"
      . /companion.sh
      companion_cargo /src /work /work/rust /work/typescript
      companion_npm /src /work /forge /work/typescript wire
      mkdir /unwind
      echo "GROUP ( $(gcc -print-file-name=libgcc_eh.a) $(gcc -print-file-name=libgcc.a) )" > /unwind/libgcc_s.so
      export RUSTFLAGS="-C target-feature=-crt-static -L native=/unwind"
      export CARGO_TARGET_AARCH64_UNKNOWN_LINUX_MUSL_LINKER=gcc CARGO_TARGET_X86_64_UNKNOWN_LINUX_MUSL_LINKER=gcc
      cd /work/typescript
      { if [ -f bun.lock ]; then bun install --frozen-lockfile; else npm ci; fi; } || exit 1
      companion_npm /src /work /forge /work/typescript origin --installed
      bun run --bun build && bun run test || exit 1
      for wrapper in index.js index.d.ts binding.js binding.d.ts; do
        cmp "$wrapper" "/src/typescript/$wrapper" || { echo "::error::napi build rewrote typescript/$wrapper"; exit 1; }
      done
      for lib in ./*.node; do
        needed=$(readelf -d "$lib" | sed -n "s/.*(NEEDED).*\[\(.*\)\]/\1/p" | sort | tr "\n" " ")
        echo "NEEDED ($lib): $needed"
        # The count as well as the name: a bare "libc.musl-"*".so.1 " pattern also matches
        # "libc.musl-aarch64.so.1 libgcc_s.so.1 ", since * spans the space (measured).
        set -- $needed
        case "$#:${1:-}" in
          "1:libc.musl-"*".so.1") ;;
          *) echo "::error::$lib must depend on musl libc and nothing else, found: $needed"; exit 1 ;;
        esac
      done
      cp ./*.node /addon/
      chown "$HOST_UID:$HOST_GID" /addon/*.node
    '
    extra_env=(-v "$addon:/addon:ro" -v "$forge_scripts:/forge:ro")
    in_alpine "oven/bun:alpine" '
      (cd /src && tar --exclude=target --exclude=node_modules --exclude="*.node" -cf - typescript) | tar -C /work -xf -
      cp /addon/*.node /work/typescript/
      . /companion.sh
      companion_npm /src /work /forge /work/typescript unpack
      cd /work/typescript
      # Without a pin (release mode, or no companions at all) nothing was unpacked: a package
      # that needs another beside it (peerDependencies) takes the registry copy its lock names,
      # as the Node container above did.
      if [ ! -f /src/.companions/env ] && grep -q "\"peerDependencies\"" package.json; then
        bun install --frozen-lockfile
      fi
      echo "== bun $(bun --version), Alpine $(cat /etc/alpine-release), $RID"
      # The package script test:bun, as the hosted legs run it: its flags, a timeout among them,
      # hold here too.
      bun run test:bun
    '
    cp "$addon"/*.node "$lib_dir/"
    ;;

  # The Fiddle backend, forced, over this library: what the universal gem runs on Alpine for
  # a Ruby no musl platform gem covers — the declared floor among them, which is why this
  # suite also runs on ruby_floor_version. The Magnus extension those platform gems carry is
  # built and tested by the ruby-magnus-musl action, not here.
  #
  # rspec is installed as a gem and run directly, without Bundler, and that is deliberate.
  # On Ruby 3.3 and 3.4 fiddle is a default gem, and Bundler resolves the newer fiddle from
  # rubygems.org and compiles its C extension, which needs a toolchain this image does not
  # have. A plain `gem install` of the published gem is satisfied by the default fiddle, so
  # this is also the closer match to what a consumer's install does.
  # The gem's own runtime dependencies (HyperTabular's on hypercast), from its gemspec, since
  # Bundler is not used: each a plain `gem install`, --conservative so that one an image
  # already has (its default or bundled fiddle) is kept rather than rebuilt from source.
  #
  # A pinned companion (.companions/env): companion_ruby puts the pinned gem, with the binaries
  # the host placed in it, on RUBYLIB, the install loop skips it (HYPER_COMPANION_GEM), and
  # after the last install it proves what this Ruby loads is the pin's, before rspec.
  ruby)
    extra_env=(-v "$forge_scripts:/forge:ro")
    in_alpine "${SUITE_IMAGE:-ruby:4.0-alpine}" '
      cp -r /src/ruby /work/ruby
      rm -rf "/work/ruby/lib/$CRATE/native/linux-x64" "/work/ruby/lib/$CRATE/native/linux-arm64"
      mkdir -p "/work/ruby/lib/$CRATE/native/$RID"
      cp "/musl/lib$CRATE.so" "/work/ruby/lib/$CRATE/native/$RID/"
      . /companion.sh
      companion_ruby /src /work /forge wire
      cd /work/ruby
      rm -f Gemfile Gemfile.lock
      gem install rspec -v "~> 3.13" --no-document --silent
      ruby -e "Gem::Specification.load(Dir[%q(*.gemspec)].first).runtime_dependencies.each { |d| next if d.name == ENV[%q(HYPER_COMPANION_GEM)]; system(%q(gem), %q(install), d.name, %q(-v), d.requirement.to_s, %q(--conservative), %q(--no-document), %q(--silent)) or abort(%(could not install #{d.name} #{d.requirement})) }"
      export "$(echo "$CRATE" | tr a-z A-Z)_PURE=1"
      companion_ruby /src /work /forge origin
      rspec
    '
    ;;

  *)
    echo "::error::unknown binding \"$binding\""
    exit 1
    ;;
esac
