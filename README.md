# EspControl Integration

<img src="https://raw.githubusercontent.com/jtenniswood/espcontrol-integration/main/brand/icon.png" alt="EspControl" width="128" height="128">

Connect your EspControl panels to Home Assistant. Pick entities for your panel layout, control the display, and back up its configuration.

Requires Home Assistant **2026.8.0 or later** and a panel with [compatible EspControl firmware](docs/compatibility.md).

<!-- ha-marketplace:exclude-start -->

## Install

[![Open EspControl in Home Assistant](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=jtenniswood&repository=espcontrol-integration&category=integration)

Open EspControl with the badge. Confirm adding the repository if prompted, then choose **Install** in Marketplace or **Download** in HACS.

To add the repository manually, use `https://github.com/jtenniswood/espcontrol-integration`.

- On Home Assistant **2026.11 and later**, open **Settings → Marketplace → Add from link** and connect GitHub if prompted.
- On Home Assistant **2026.8 through 2026.10**, open **HACS → ⋮ → Custom repositories** and add the repository as an **Integration**.

<!-- ha-marketplace:exclude-end -->

## Connect your panel

1. Restart Home Assistant after downloading with HACS, or if Marketplace prompts you.
2. Under **Settings → Devices & services**, confirm the discovered **EspControl** panel. If it doesn't appear, choose **Add Integration → EspControl** and enter the panel's device ID and network address.
3. Keep the same panel connected through **ESPHome** and enable **Allow the device to perform Home Assistant actions**. On the EspControl device page, select **Visit** to open the panel configurator.

## What you can do

- **Build your panel layout.** Search for Home Assistant entities by name, room, or device in the panel configurator. The picker uses your existing ESPHome connection without asking for a Home Assistant token.
- **Control and monitor your panel.** Adjust the backlight, use the panel's controls in automations, and check its sensors from the EspControl device page in Home Assistant.
- **See recent sensor trends.** On supported firmware, numeric sensor cards can fill in their graphs from Home Assistant History.
- **Automate the display.** Open a subpage, show an entity popup, return to the home screen, or send a reminder from a Home Assistant automation.
- **Set up speaker groups.** Use **Add speaker group** to choose compatible speakers from the same music system for your panel's media card.
- **Back up your layout and settings.** In the panel's **Configure** dialog, turn on **Save a daily panel backup**. Home Assistant keeps the latest seven successful days in the folder shown in **Configure**. For a protected panel, enter its web sign-in. To restore a saved file, open **System → Backup → Import** in the panel configurator.

## More information

- [EspControl user guides](https://espcontrol.app/)
- [Firmware compatibility and troubleshooting](docs/compatibility.md)
- [Architecture, development, and releases](docs/architecture.md)
