# Third-party notices

The following fonts in `app/static/fonts/` are distributed under the
SIL Open Font License, Version 1.1. Each linked licence file includes the copyright
notice and full terms for both subsets.

## Host Grotesk

Copyright 2023 The Host Grotesk Project Authors (https://github.com/Element-Type/HostGrotesk)

[Host Grotesk licence](app/static/fonts/HostGrotesk-OFL.txt) covers
`host-grotesk-latin.woff2` and `host-grotesk-latin-ext.woff2`.

## Reddit Mono

Copyright © 2020-23, Reddit, Inc. (https://github.com/reddit/redditsans)

[Reddit Mono licence](app/static/fonts/RedditMono-OFL.txt) covers
`reddit-mono-latin.woff2` and `reddit-mono-latin-ext.woff2`.

## Pango

Assizio uses [GNOME Pango 1.56.3](https://download.gnome.org/sources/pango/1.56/pango-1.56.3.tar.xz)
under the LGPL for PDF text layout. The source archive has SHA-256
`2606252bc25cd8d24e1b7f7e92c3a272b37acd6734347b73b47a482834ba2491`.

The patches in `build-support/pango/` backport only the library changes
from two GNOME commits by Matthias Clasen.

- The [fix for CVE-2026-147322](https://gitlab.gnome.org/GNOME/pango/-/commit/25f693e31db033e7db3dc98206af016dfbafd383) checks text ranges in `pango/break.c`.
- The [fix for CVE-2026-147323](https://gitlab.gnome.org/GNOME/pango/-/commit/8aa2f8e92142841049f2b6a25f583674db119719) checks buffer bounds in `pango/pango-item.c`.

The image contains the shared libraries in `/usr/local/lib`. The licence
is at `/usr/local/share/doc/pango/COPYING` alongside the source archive
and patches. See the source files for copyright notices.
