# UAL Blender 0.3.102

## Highlights

Drag an asset onto any surface and it lands there, or let it fall with Physics Drop. Blender now tells you when a new UAL version is out, with an Update button.

## New features

- Drop meshes on ground, terrain, slopes and walls. Hold Shift to switch between tilted and upright, hold Ctrl to snap to the grid, press R to turn 45 degrees
- Physics Drop: assets fall, bounce, roll and come to rest. Turn it on with P while dragging, or with the button beside Drop
- Type a number from 2 to 100 while dragging to drop that many copies. Random Size and Random Rotation can be turned on or off
- Imported assets are kept in one UAL Assets collection, each with its own color
- Update message with an Update button. You can skip a version or turn off Notify About Updates in Preferences
- A ring shows where the asset will land, and a progress marker stays there while it downloads

## Improvements

- A material dropped on one copy changes only that copy. Press A while dragging to change all copies
- Every HDRI starts with its own clean world settings
- Leaves, glass, gloss maps and UDIM textures get the right material setup
- Different assets and different sizes are kept in their own library folders
- The same asset can no longer be downloaded twice at the same time
- The progress bar shows the size downloaded and the correct speed
- The large preview stays open when you move the mouse slightly over a thumbnail

## Fixes

- Textures go to the right asset and material when several share a folder
- Settings are kept after a clean install
- Match Size and Unit Scale work on assets made of several parts
- Poly Haven downloads use the size and format you picked
- Download & install update no longer fails to start

## Compatibility

Blender 4.2+, tested on 5.2

**Note:** Do not install Community and Pro side by side. Uninstall one before installing the other.
