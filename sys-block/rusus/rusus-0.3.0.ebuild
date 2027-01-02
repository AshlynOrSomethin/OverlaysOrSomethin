EAPI=8

# The release tarball contains every crate, along with a Cargo configuration
# that overrides the one from cargo.eclass, so there is nothing to fetch.
CRATES=""
RUST_MIN_VER="1.93.0"

inherit cargo xdg

DESCRIPTION="Create bootable USB drives from Windows and Linux images"
HOMEPAGE="https://github.com/PulsarMC/Rusus"
SRC_URI="https://github.com/PulsarMC/Rusus/releases/download/v${PV}/${P}.tar.xz"

LICENSE="GPL-3+"
# Crates
LICENSE+=" Apache-2.0 BSD BSD-2 CC0-1.0 ISC MIT MPL-2.0 Unicode-3.0 ZLIB"
SLOT="0"
KEYWORDS="~amd64 ~x86"
IUSE="+gui +webui"
RESTRICT="mirror"

# Most of the libraries are loaded at run time.
RDEPEND="
  app-arch/wimlib
  sys-fs/exfatprogs
  sys-fs/ntfs3g[ntfsprogs]
  sys-fs/udftools
  gui? (
    dev-libs/wayland
    sys-auth/polkit
    x11-libs/libX11
    x11-libs/libXcursor
    x11-libs/libXi
    x11-libs/libxkbcommon[X]
    x11-themes/adwaita-icon-theme
  )
  webui? (
    sys-auth/polkit
    x11-misc/xdg-utils
  )
"
DEPEND="gui? ( x11-libs/libxkbcommon )"
BDEPEND="gui? ( virtual/pkgconfig )"

src_configure() {
  local myfeatures=(
    $(usev gui)
    $(usev webui)
  )
  cargo_src_configure --no-default-features --package rusus
}

src_install() {
  dobin "$(cargo_target_dir)/rusus"
  dodoc README.md
  use gui && emake install-data DESTDIR="${D}" PREFIX="${EPREFIX}/usr"
}

pkg_postinst() {
  xdg_pkg_postinst

  elog "Writing Windows media needs Linux 7.1 or newer with CONFIG_NTFS_FS."
  if use gui; then
    elog "The graphical interface needs a polkit agent, and a desktop portal"
    elog "such as sys-apps/xdg-desktop-portal-gtk to choose an image."
  fi
}
