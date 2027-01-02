#!/bin/bash
# Runs inside a Gentoo stage3 container, started by test_updates.py.
# Installs each package given as category/name into a scratch directory, and
# prints one "RESULT <package> ok" or "RESULT <package> failed: <reason>" line.
# The overlay is mounted read-only at /src, logs go to /logs.

set -u

cat >> /etc/portage/make.conf <<'CONF'
ACCEPT_LICENSE="*"
# A container has no privileges to set these up.
FEATURES="-sandbox -usersandbox -ipc-sandbox -network-sandbox -pid-sandbox getbinpkg"
CONF
mkdir -p /etc/portage/{repos.conf,package.accept_keywords,package.use}
cat > /etc/portage/repos.conf/test.conf <<'CONF'
[DEFAULT]
main-repo = gentoo
[gentoo]
location = /var/db/repos/gentoo
[OverlaysOrSomethin]
location = /overlay
auto-sync = no
CONF
echo '*/*::OverlaysOrSomethin **' > /etc/portage/package.accept_keywords/test
# All the fonts take up 17 GB while installing. They all have the same layout.
echo 'media-fonts/nerd-fonts -* nerdfontssymbolsonly hack' > /etc/portage/package.use/test
cp -r /src /overlay

getuto > /logs/getuto.log 2>&1

# Prints why an installed image is broken even though the ebuild succeeded, such
# as when upstream moved files and the ebuild skipped them.
check_image() {
  local image=$1 link target desktop line command

  if [[ -z $(find "${image}" -type f -size +0 -print -quit) ]]; then
    echo "no files were installed"
    return
  fi

  while IFS= read -r -d '' link; do
    target=$(readlink "${link}")
    [[ ${target} == /* ]] || target=$(realpath -ms "${link%/*}/${target}")
    target=${target#"${image}"}
    # A link to another link is checked on its own.
    if [[ ! -e ${image}${target} && ! -L ${image}${target} && ! -e ${target} ]]; then
      echo "${link#"${image}"} points to ${target}, which does not exist"
    fi
  done < <(find "${image}" -type l -print0)

  while IFS= read -r -d '' desktop; do
    while IFS= read -r line; do
      line=${line#Exec=}
      if [[ ${line} == 'env '* ]]; then
        line=${line#env }
        while [[ ${line%% *} == *=* ]]; do line=${line#* }; done
      fi
      if [[ ${line} == '"'* ]]; then
        command=${line#\"}
        command=${command%%\"*}
      else
        command=${line%% *}
      fi
      if [[ ${command} == /* ]]; then
        [[ -e ${image}${command} || -L ${image}${command} || -e ${command} ]] && continue
      else
        [[ -e ${image}/usr/bin/${command} || -L ${image}/usr/bin/${command} ]] && continue
        type -P "${command}" > /dev/null && continue
      fi
      echo "${desktop##*/} starts ${command}, which does not exist"
    done < <(grep '^Exec=' "${desktop}" | sort -u)
  done < <(find "${image}/usr/share/applications" -name '*.desktop' -print0 2> /dev/null)
}

test_package() {
  local package=$1 name=${1#*/} ebuild problems
  local log=/logs/${name}.log tmp=/var/tmp/test/${name}

  # Everything the package needs to build, but not what it needs to run.
  if ! emerge --quiet --onlydeps --onlydeps-with-rdeps=n --autounmask-continue \
    "${package}::OverlaysOrSomethin" > "${log}" 2>&1; then
    echo "RESULT ${package} failed: unable to install the build dependencies"
    return
  fi

  mkdir -p "${tmp}"
  for ebuild in /overlay/"${package}"/*.ebuild; do
    if ! PORTAGE_TMPDIR=${tmp} ebuild "${ebuild}" clean install >> "${log}" 2>&1; then
      echo "RESULT ${package} failed: ${ebuild##*/} does not install"
      rm -rf "${tmp}"
      return
    fi
    problems=$(check_image "$(echo "${tmp}"/portage/*/*/image)" | head -n 3 | paste -sd ';')
    rm -rf "${tmp:?}"/portage
    if [[ -n ${problems} ]]; then
      echo "RESULT ${package} failed: ${problems}"
      rm -rf "${tmp}"
      return
    fi
  done
  rm -rf "${tmp}"
  echo "RESULT ${package} ok"
}

for package; do
  test_package "${package}"
done
# The logs belong to root otherwise, and the runner could not read them.
chmod -R a+rwX /logs
