# Geoduet for QGIS

Open ArcGIS Pro projects in QGIS, make finished map pages, and type what the map should do. An AI can help, with your
approval.

**This plugin needs the Geoduet app.** The plugin is free software. The app is a separate program for Windows 10 and 11
from [geoduet.com](https://geoduet.com). It is free for everyone too, but it is not open source. It needs a key: press **Get my free
key** in the panel, type in your email address on the website, and paste the key. Each computer needs a key of its own.

## What you need

- QGIS 3.40 or newer, including QGIS 4.
- The Geoduet app on the same Windows computer. Without it the panel says where to get it. [The file from our website](https://geoduet.com/key) brings both:
  this plugin and the app.
- No ArcGIS. An AI only if you want one.

## ArcGIS files

- **Project > Open** opens `.aprx`, `.mapx` and `.pagx` files. They also appear under Recent Projects.
- **Drop** them on the QGIS window. A dropped `.lyrx` file adds its layers to the open project.
- **Browser panel:** double-click an ArcGIS file.
- **Processing Toolbox > Geoduet** converts one file, or a whole folder with *Execute as Batch Process*.
- **Plugins > Geoduet > Check a Folder of ArcGIS Files…** looks at every project in a folder and shows what will carry
  over, before you convert anything.
- **Plugins > Geoduet > Save for ArcGIS Pro (Beta)** writes the open project as an ArcGIS Pro project (.aprx) with its
  maps and pages, and a report. Double-click it. Single map and layout files for a project you already have lie next to it. Layers that
  ArcGIS Pro can't open (GeoJSON, KML, text files, databases, temporary layers) are copied into a file geodatabase next to it.
- **Add OpenStreetMap** appears after opening a project that had an Esri background map, which only works in Esri's apps.
- **Plugins > Geoduet > Find Missing Data…** finds the files of layers after folders were moved, and links them again.

ArcGIS files are only read. The opened project stays unsaved until you save it, and a report lists anything that needs a
second look.

## Tell the map what to do

Open the panel with **Plugins > Geoduet** and type a wish, such as *buildings within 50 metres of a canal* or *colour the
buildings by height*.

- **Do it** shows what will happen, and then does it. It works offline and without AI.
- **Undo** takes the whole wish back, however many steps it had.
- When it doesn't understand a wish, it says so and changes nothing.

## Map pages

Look under **Map pages** in the panel: up to four finished pages, made from the map you have open.

- **Your logo…** puts your name, logo and colour on every page.
- **Add to project** puts the page into the project as a print layout that you can change.
- **Export** saves it as a PDF or a picture.
- When you open an ArcGIS file, the best page is added by itself. Untick **Add a page automatically** to stop that.
- Zoom in on a part of the map first, and the pages show that part.

## Working with an AI

**Your AI…** opens a window with two ways:

1. **An AI app you already have**, such as Claude, ChatGPT, Cursor or VS Code. Press **Connect** beside its name and start
   the app again. Then press **Let my AI app work in QGIS** in the panel, and ask the app something about your map.
2. **An API key of your own** from OpenAI, Anthropic, Google or OpenRouter, or a model on your own computer (LM Studio,
   Ollama). Then type a wish in the panel and press **Ask AI**. The provider charges your account for it.

In both cases:

- An AI can only use the tools of this plugin. It can't run Python or other code in your maps.
- Before a change, QGIS shows what the AI wants to do. You choose **Allow** or **Refuse**. **Allow changes without asking**
  skips the questions, and is off again after QGIS restarts.
- **Undo last change** takes back what it did. **Undo to backup…** brings back a saved copy of the project at any time.
- Every Processing tool it runs is in **Processing > History**, where you can check it and run it again yourself.

## Privacy and safety

- **Your maps stay on your computer.** They are never sent to geoduet.com.
- **What goes online:** the app asks geoduet.com whether your key is valid. It sends the key, a scrambled
  number that stands for your computer, and its version. The OpenStreetMap background, if you add it, comes
  from openstreetmap.org. With an API key of your own, your question and what the AI looks at (names, sample rows, pictures of
  the map) go from the app straight to that provider.
- **Local only:** the plugin listens only on `127.0.0.1`, on a random port, and only while an AI may work in QGIS. It needs a
  token that only your user account can read.
- **Backups:** before every change by an AI, a copy of your project goes to `~/.geoduet/backups/` (the newest 20 per project).

## Help

Questions and problems: [github.com/thaparSAAB14/geoduet-qgis/issues](https://github.com/thaparSAAB14/geoduet-qgis/issues) or
connect@geoduet.com. The guide is at [geoduet.com/guide](https://geoduet.com/guide).

## Licence

GNU General Public License v2.0 or later (GPL-2.0-or-later). See `LICENSE`. The Geoduet app is a separate program with its own
terms.

Geoduet is independent. It is not made, approved or supported by Esri or QGIS.ORG. ArcGIS Pro is a trademark of Esri. QGIS is a
trademark of QGIS.ORG.
