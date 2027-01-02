EAPI=8

inherit desktop optfeature xdg

MY_P="${PN}-v${PV}-x86_64-unknown-linux-gnu"

DESCRIPTION="Show your system information as Discord Rich Presence (binary)"
HOMEPAGE="https://fetchcord.org/ https://github.com/fetchcord/FetchCord"
SRC_URI="
  amd64? ( https://github.com/fetchcord/FetchCord/releases/download/v${PV}/${MY_P}.tar.gz -> ${P}-amd64.tar.gz )
  https://raw.githubusercontent.com/fetchcord/FetchCord/v${PV}/packaging/fetchcord.svg -> ${P}.svg
"
S="${WORKDIR}/${MY_P}"

LICENSE="MIT"
SLOT="0"
KEYWORDS="-* amd64"
RESTRICT="mirror strip"

QA_PREBUILT="usr/bin/fetchcord"

src_unpack() {
  unpack "${P}-amd64.tar.gz"
}

src_install() {
  # fetchcord only updates itself when it lives outside of /usr/bin, so keep it there.
  dobin fetchcord

  newicon -s scalable "${DISTDIR}/${P}.svg" fetchcord.svg
  # The menu entry starts the background app, not the terminal tool.
  make_desktop_entry --eapi9 fetchcord -a app -n FetchCord -i fetchcord -c Utility \
    -C "Show your system information as Discord Rich Presence"

  dodoc README.md NOTICE.md
}

pkg_postinst() {
  xdg_pkg_postinst

  optfeature "fuller hardware detection" app-misc/fastfetch

  elog "FetchCord 4 is a rewrite and does not read the settings of FetchCord 2."
  elog "Run 'fetchcord ui' to choose the cards, and 'fetchcord autostart enable'"
  elog "to start it at login."
}
