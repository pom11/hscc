kind: Fixed
task: t_2afea412

macOS Settings compiles and themes with the selected app theme: the shared
Appearance editor's sidebar row referenced a `ForEach`-local name the macOS
target compiles but never defines, and the mac app root injected no theme
environment at all. HSCCMacApp now owns the one app-root `appTheme` state
(seeded from the shared App Group selection, exactly like HSCCApp) and injects
value + setter + window scheme into the Settings scene, so the Appearance tab
renders the SELECTED theme instead of the shipped default; the Settings
window's hardcoded dark `preferredColorScheme` is gone with it.
