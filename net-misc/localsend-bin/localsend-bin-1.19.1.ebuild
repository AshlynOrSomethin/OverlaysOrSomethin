EAPI=8

inherit unpacker xdg

DESCRIPTION="LocalSend cross-platform local file sharing app (binary)"
HOMEPAGE="https://localsend.org https://github.com/localsend/localsend"
SRC_URI="amd64? ( https://github.com/localsend/localsend/releases/download/v${PV}/LocalSend-${PV}-linux-x86-64.deb -> ${P}.deb )"
S="${WORKDIR}"

LICENSE="Apache-2.0"
SLOT="0"
KEYWORDS="amd64"
RESTRICT="strip mirror"

RDEPEND="
  dev-libs/glib:2
  dev-libs/libayatana-appindicator
  dev-libs/libdbusmenu
  media-libs/fontconfig
  media-libs/harfbuzz:=
  media-libs/libepoxy
  media-libs/libglvnd
  x11-libs/cairo
  x11-libs/gdk-pixbuf:2
  x11-libs/gtk+:3
  x11-libs/pango
  x11-misc/xdg-user-dirs
"

QA_PREBUILT="*"

src_install() {
  # Die when upstream moves things around instead of installing half a package.
  [[ -x opt/localsend_app/localsend_app ]] || die "LocalSend is not in opt/localsend_app"

  insinto /opt
  doins -r opt/localsend_app
  fperms 0755 /opt/localsend_app/localsend_app

  dosym ../../opt/localsend_app/localsend_app /usr/bin/localsend_app
  dosym localsend_app /usr/bin/localsend

  insinto /usr/share
  doins -r usr/share/{applications,icons}
}
