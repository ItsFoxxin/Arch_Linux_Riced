-- Fox Den desktop service
-- These are launched once whenever a new Hyprland session starts

hl.on("hyprland.start",
function()
	hl.exec_cmd("waybar")
	hl.exec_cmd("swaync")
	hl.exec_cmd("fcitx5 -d")
	hl.exec_cmd("systemctl --user start hyprpolkitagent.service")
	-- Supervised wallpaper: static Hyprpaper fallback first, then one mpvpaper per output.
	-- Single instance; resolves local assets and monitors at start (see docs/ANIMATED_WALLPAPER_LIFECYCLE.md).
	hl.exec_cmd("$HOME/.config/hypr/scripts/foxden-wallpaper.sh")
end)
