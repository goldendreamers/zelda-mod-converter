# Zelda Mod Converter (`zmc`)

Open-source CLI & PyQt6 desktop tool for converting and merging **The Legend of Zelda: Breath of the Wild** (Wii U ↔ Switch 1.5.0) and **Tears of the Kingdom** mods.

> **GameBanana Page:** *(link will be added once published)*

## Features

- **Wii U → Switch 1.5.0 BotW Conversion (`zmc convert`):**
  - Unpacks `.zip`, `.bnp` (BCML), or raw mod folders (`romfs`, `exefs`, `content`, Cemu graphicPacks).
  - Translates endianness and formats across **SARC**, **BYML**, **AAMP**, **BFRES** (models/textures), **BFLYT** (UI layouts + Switch TEV mode fixes), **MSBT** (text, preserving vanilla 1.5.0/DLC labels), **BFEVFL** (event flows), **Ecosystem (`.sbeco`)**, and **EFTB → VFXB (`.sesetlist`)** particle effects with automatic vanilla donor matching.
  - Rebuilds Switch `ResourceSizeTable.product.srsizetable` (RSTB) and validates output integrity before packaging.
- **Multi-Mod Merger (`zmc merge`):**
  - Merges dozens of converted Switch BotW mods into a single unified Base + DLC overlay (`Bootup.pack`, `TitleBG.pack`, `AocMainField.pack`, `ActorInfo.product.sbyml`, `gamedata.ssarc`, `savedataformat.ssarc`, `EventInfo.product.sbyml`, `Msg_*.product.ssarc`, `MainField` map units with automatic custom `HashId` collision remapping, and RSTB).
  - Automatically honors intentional vanilla save-flag pruning and keeps `game_data.sav` safely under BotW's 1 MiB write limit so large modpacks (e.g., Second Wind + Relics of the Past + Linkle + weapon/quest packs) save and load cleanly.
- **Desktop GUI (`zmc-gui`):** PyQt6 interface for inspecting, converting, merging, and installing directly to Eden/Ryujinx/Yuzu load directories.
- **Extended Memory Helper:** Generates the Switch 1.5.0 `+512 MiB` heap `exefs/1.5.0.pchtxt` patch for emulators running in 8 GB DRAM mode.

## AI Disclosure

This project was developed with heavy assistance from AI coding agents (used for binary format reverse-engineering, writing Python translators/mergers, debugging emulator logs, and writing unit tests). All conversion and merge logic is deterministic Python covered by an automated `pytest` suite (`101` tests).

## Requirements

- Python 3.12+ and [`uv`](https://docs.astral.sh/uv/)
- Legally dumped base game files (Switch BotW 1.5.0 and/or Wii U BotW 1.5.0) — **no game assets or copyrighted files are included in this repository.**

## Setup

```bash
git clone https://github.com/goldendreamers/zelda-mod-converter.git
cd zelda-mod-converter
uv sync
uv run zmc init-config
```

Edit `dumps.toml` (see `dumps.example.toml`) to point to your local game dumps.

## Usage

```bash
# Inspect any mod archive or directory
uv run zmc inspect /path/to/mod.bnp

# Convert a Wii U BotW mod to Switch 1.5.0
uv run zmc convert /path/to/mod.bnp --to botw_switch_1.5.0 --out-dir outputs

# Merge multiple Switch 1.5.0 mods into one pack (optionally install to Eden)
uv run zmc merge /path/to/mod1 /path/to/mod2 --name my_merge --to botw_switch_1.5.0 --out-dir outputs --install eden

# Launch the PyQt6 GUI
uv run zmc-gui

# Run the test suite
uv run pytest
```

## License

MIT — see [LICENSE](LICENSE).
