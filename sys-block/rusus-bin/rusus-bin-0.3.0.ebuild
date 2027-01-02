EAPI=8

inherit unpacker xdg

MY_PN="${PN%-bin}"

DESCRIPTION="Create bootable USB drives from Windows and Linux images (binary package)"
HOMEPAGE="https://github.com/PulsarMC/Rusus"
BASE_URI="https://github.com/PulsarMC/Rusus/releases/download/v${PV}/${MY_PN}_${PV}-1"
SRC_URI="
  amd64? ( ${BASE_URI}_amd64.deb -> ${P}-amd64.deb )
  x86? ( ${BASE_URI}_i386.deb -> ${P}-x86.deb )
"
S="${WORKDIR}"

LICENSE="GPL-3+"
# Crates
LICENSE+=" Apache-2.0 BSD BSD-2 CC0-1.0 ISC MIT MPL-2.0 Unicode-3.0 ZLIB"
SLOT="0"
KEYWORDS="-* ~amd64 ~x86"
RESTRICT="mirror strip"

# Most of the libraries are loaded at run time.
RDEPEND="
  !sys-block/rusus
  app-arch/wimlib
  dev-libs/wayland
  sys-auth/polkit
  sys-fs/exfatprogs
  sys-fs/ntfs3g[ntfsprogs]
  sys-fs/udftools
  x11-libs/libX11
  x11-libs/libXcursor
  x11-libs/libXi
  x11-libs/libxkbcommon[X]
  x11-misc/xdg-utils
  x11-themes/adwaita-icon-theme
"

QA_PREBUILT="usr/bin/rusus"

src_install() {
  dobin usr/bin/rusus
  insinto /usr/share
  doins -r usr/share/{applications,icons,metainfo}
}

pkg_postinst() {
  xdg_pkg_postinst

  elog "Writing Windows media needs Linux 7.1 or newer with CONFIG_NTFS_FS."
  elog "The graphical interface needs a polkit agent, and a desktop portal"
  elog "such as sys-apps/xdg-desktop-portal-gtk to choose an image."
}
