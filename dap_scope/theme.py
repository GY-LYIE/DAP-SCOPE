from dataclasses import dataclass, fields


FONT = "Microsoft YaHei UI"
MONO_FONT = "Consolas"


@dataclass(frozen=True)
class Theme:
    key: str
    name: str
    # 基础界面
    page: str
    card: str
    border: str
    ink: str
    muted: str
    accent: str
    accent_active: str
    accent_disabled: str
    accent_disabled_fg: str
    on_accent: str
    # 顶部栏与页签
    banner_bg: str
    banner_fg: str
    banner_status: str
    nav_fg: str
    nav_hover_bg: str
    nav_hover_fg: str
    nav_selected_bg: str
    nav_selected_fg: str
    nav_selected_border: str
    header_button_bg: str
    header_button_hover: str
    header_button_border: str
    header_button_fg: str
    # 普通按钮
    button_bg: str
    button_hover: str
    button_border: str
    button_fg: str
    button_disabled_bg: str
    button_disabled_fg: str
    # 切换态按钮（如「全选」）
    toggle_bg: str
    toggle_hover: str
    toggle_border: str
    toggle_fg: str
    # 输入框与表格
    input_bg: str
    input_disabled_bg: str
    input_border: str
    input_focus_light: str
    heading_bg: str
    select_bg: str
    section_fg: str
    # 滚动条
    scroll_bg: str
    scroll_trough: str
    scroll_active: str
    scroll_pressed: str
    scroll_border: str
    scroll_arrow: str
    # 波形画布
    canvas_bg: str
    plot_bg: str
    ruler_bg: str
    grid: str
    zero_grid: str
    minor_tick: str
    axis: str
    tick_text: str
    cursor_pinned: str
    badge_bg: str


LIGHT = Theme(
    key="light",
    name="浅蓝白（默认）",
    page="#F4F7FB",
    card="#FFFFFF",
    border="#E3E9F1",
    ink="#1F2D3D",
    muted="#6A7B8F",
    accent="#2B7BCB",
    accent_active="#2268B0",
    accent_disabled="#DCE8F5",
    accent_disabled_fg="#98AEC4",
    on_accent="#FFFFFF",
    banner_bg="#FFFFFF",
    banner_fg="#1F2D3D",
    banner_status="#6A7B8F",
    nav_fg="#52657A",
    nav_hover_bg="#F1F5FA",
    nav_hover_fg="#1F2D3D",
    nav_selected_bg="#E8F2FC",
    nav_selected_fg="#236BB5",
    nav_selected_border="#E8F2FC",
    header_button_bg="#FFFFFF",
    header_button_hover="#F4F7FB",
    header_button_border="#DCE4EE",
    header_button_fg="#334155",
    button_bg="#FFFFFF",
    button_hover="#F4F7FB",
    button_border="#DCE4EE",
    button_fg="#334155",
    button_disabled_bg="#F8FAFC",
    button_disabled_fg="#A3B1C2",
    toggle_bg="#E8F2FC",
    toggle_hover="#DCEBFA",
    toggle_border="#B8D3EE",
    toggle_fg="#236BB5",
    input_bg="#FFFFFF",
    input_disabled_bg="#F6F8FB",
    input_border="#DCE4EE",
    input_focus_light="#E8F1FA",
    heading_bg="#F3F6FA",
    select_bg="#E1EEFB",
    section_fg="#2A6FB4",
    scroll_bg="#CBD5E1",
    scroll_trough="#F4F7FB",
    scroll_active="#B4C2D1",
    scroll_pressed="#9AACBE",
    scroll_border="#E3E9F1",
    scroll_arrow="#6A7B8F",
    canvas_bg="#FFFFFF",
    plot_bg="#FCFDFE",
    ruler_bg="#F5F8FC",
    grid="#E7EEF5",
    zero_grid="#C4D3E2",
    minor_tick="#9DB0C3",
    axis="#B6C7D8",
    tick_text="#6A7B8F",
    cursor_pinned="#1F2D3D",
    badge_bg="#FFFFFF",
)

CLASSIC = Theme(
    key="classic",
    name="经典蓝绿",
    page="#EDF3F7",
    card="#FFFFFF",
    border="#DCE5ED",
    ink="#14263D",
    muted="#50647A",
    accent="#00776C",
    accent_active="#006357",
    accent_disabled="#EDF4F3",
    accent_disabled_fg="#50647A",
    on_accent="#FFFFFF",
    banner_bg="#10263C",
    banner_fg="#FFFFFF",
    banner_status="#A6E8D9",
    nav_fg="#C1D9E7",
    nav_hover_bg="#1B364D",
    nav_hover_fg="#FFFFFF",
    nav_selected_bg="#234158",
    nav_selected_fg="#A6E8D9",
    nav_selected_border="#3A6575",
    header_button_bg="#10263C",
    header_button_hover="#1B364D",
    header_button_border="#3A6575",
    header_button_fg="#C1D9E7",
    button_bg="#F3F7FB",
    button_hover="#E4EEF6",
    button_border="#DCE5ED",
    button_fg="#14263D",
    button_disabled_bg="#F6F8FA",
    button_disabled_fg="#50647A",
    toggle_bg="#00776C",
    toggle_hover="#006357",
    toggle_border="#00776C",
    toggle_fg="#FFFFFF",
    input_bg="#FFFFFF",
    input_disabled_bg="#F4F6F8",
    input_border="#DCE5ED",
    input_focus_light="#eeebe7",
    heading_bg="#EBF2F7",
    select_bg="#DCEFEA",
    section_fg="#10263C",
    scroll_bg="#AEC1D1",
    scroll_trough="#EDF3F7",
    scroll_active="#96AFC2",
    scroll_pressed="#829DB2",
    scroll_border="#DCE5ED",
    scroll_arrow="#50647A",
    canvas_bg="#FFFFFF",
    plot_bg="#F6FAFC",
    ruler_bg="#F0F5F9",
    grid="#DCE8EF",
    zero_grid="#B9CBD9",
    minor_tick="#8CA3B5",
    axis="#9CB2C5",
    tick_text="#50647A",
    cursor_pinned="#14263D",
    badge_bg="#FFFFFF",
)

THEMES = {LIGHT.key: LIGHT, CLASSIC.key: CLASSIC}
THEME_KEYS = tuple(THEMES)
DEFAULT_THEME = LIGHT.key
THEME_ROLES = frozenset(item.name for item in fields(Theme) if item.name not in ("key", "name"))


def get_theme(key: str | None = None) -> Theme:
    return THEMES.get(key, LIGHT)
