# Geoduet for QGIS

A QGIS plugin that opens ArcGIS Pro projects, makes finished map pages, and does what you type. An AI can help, with your approval.

![QGIS with an ArcGIS Pro project of Amsterdam open, and the Geoduet panel on the right: a box to type in, three suggestions with a Do it button, and the switch that lets an AI app work here](.github/open.jpg)

<sub>Map data © OpenStreetMap contributors.</sub>

**It needs the Geoduet app.** This plugin is free software (GPL-2.0-or-later). The app is a separate program for Windows 10 and 11
from [geoduet.com](https://geoduet.com). It is free for everyone too, but it is not open source. It needs a key, which you get
[on the website](https://geoduet.com/key) at once. Without the app, the panel only says where to get it.

- **How to use it:** [geoduet_qgis/README.md](geoduet_qgis/README.md), or the guide at [geoduet.com/guide](https://geoduet.com/guide)
- **Problems and ideas:** [open an issue](https://github.com/thaparSAAB14/geoduet-qgis/issues). Please don't attach maps or data that aren't yours to share.
- **Security problems:** write to connect@geoduet.com instead of opening an issue.
- **News:** [LinkedIn](https://www.linkedin.com/in/geoduet), [Instagram](https://www.instagram.com/geoduet.app), [X](https://x.com/geoduet) and
  [Reddit](https://www.reddit.com/user/geoduetapp)

## Install

Get the file for QGIS at [geoduet.com/key](https://geoduet.com/key), together with your free key. It brings the plugin and the app. In QGIS, choose
**Plugins > Manage and Install Plugins > Install from ZIP**. [The guide](https://geoduet.com/guide#install) shows every step.

The plugin alone is in QGIS's own list, and as `geoduet_qgis-….zip` under [Releases](https://github.com/thaparSAAB14/geoduet-qgis/releases).

## What is in here

| Folder | |
|---|---|
| `geoduet_qgis/` | The plugin, exactly as in the zip. It works in QGIS 3.40 and newer, and in QGIS 4 |
| `tests/` | Tests that run inside QGIS without a window |

```bash
docker run --rm --network none -e QT_QPA_PLATFORM=offscreen -v "$PWD":/app:ro qgis/qgis:ltr python3 -B /app/tests/test_plugin.py
```

Every change is tested in four QGIS versions and with the scanners of plugins.qgis.org. A tag such as `v1.0.6` becomes a release here
and goes to [plugins.qgis.org](https://plugins.qgis.org/plugins/geoduet_qgis/): see [release.yml](.github/workflows/release.yml).

The parts that read and write ArcGIS files, design the pages and understand sentences are in the app. The plugin starts the app
as a separate program and reads its answers.

## Licence

GPL-2.0-or-later, see [LICENSE](LICENSE). The app has its own terms.

Geoduet is independent. It is not made, approved or supported by Esri or QGIS.ORG. ArcGIS Pro is a trademark of Esri. QGIS is a
trademark of QGIS.ORG.
