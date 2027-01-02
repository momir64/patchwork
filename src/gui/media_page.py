"""Poster wall - one component for a media library (Shows / Movies / Albums) and for a group (mixed kinds)."""
import math
from collections import OrderedDict
from pathlib import Path

from PySide6.QtCore import QAbstractListModel, QTimer, QModelIndex, QPointF, QRect, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QKeySequence, QShortcut, QColor, QFont, QFontMetrics, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (QApplication, QComboBox, QFileDialog, QHBoxLayout, QInputDialog, QLabel, QLineEdit, QListView,
                               QMenu, QMessageBox, QPushButton, QSizePolicy, QSlider, QStackedLayout, QStyle, QStyledItemDelegate,
                               QVBoxLayout, QWidget)

from ..core import covers, editions, singles
from ..core.library import IMG_EXT, title_from_label
from ..core.names import fold, norm_key, safe_filename, sort_key
from . import icons, theme
from .chrome import ask_text, confirm, notify
from .common import Job
from .widgets import Btn, FlowLayout, SearchCombo, SearchBox, Segmented, StatusLabel, button, label

ROLE_KIND = Qt.ItemDataRole.UserRole
ROLE_LABEL = ROLE_KIND + 1
ROLE_FAV = ROLE_KIND + 2
ROLE_SEL = ROLE_KIND + 3
ROLE_PIX = ROLE_KIND + 4
ROLE_SUB = ROLE_KIND + 5
ALL = "__all__"
KIND_ICON = {"shows": "tv", "movies": "film", "albums": "disc", "images": "image"}


def display_title(lib, label):
    return lib.name(label)


def display_sub(lib, label):
    m = lib.meta.get(label)
    if lib.kind == "albums":
        return (m.get("creators") or [""])[0]
    bits = [str(m["year"]) if m.get("year") else "", (lib.meta.values(label, "genre") or [""])[0]]
    return "  ·  ".join(b for b in bits if b)


def tooltip(lib, label):
    m = lib.meta.get(label)
    lines = [f"<b>{display_title(lib, label)}</b>"]
    if lib.kind == "images":                                  # your own images only have a name and a size
        p = lib.poster(label)
        try:
            from PIL import Image
            with Image.open(p) as im:
                lines.append(f"<span style='color:{theme.MUTED}'>Size:</span> {im.width} × {im.height}")
        except Exception:
            pass
        return "<br>".join(lines)
    for key, name in (("year", "Year"), ("genres", "Genres"), ("countries", "Countries"), ("languages", "Languages"),
                      ("creators", {"albums": "Artist", "movies": "Director"}.get(lib.kind, "Creators")), ("studio", "Studio")):
        v = lib.meta.values(label, "genre") if (key == "genres" and lib.kind == "albums") else m.get(key)
        if v:
            lines.append(f"<span style='color:{theme.MUTED}'>{name}:</span> {', '.join(v) if isinstance(v, list) else v}")
    try:
        r = float(m.get("rating") or 0)
    except (TypeError, ValueError):
        r = 0
    if r > 0:
        lines.append(f"<span style='color:{theme.MUTED}'>Rating:</span> {r:.1f}")
    return "<br>".join(lines)


class ItemModel(QAbstractListModel):
    def __init__(self, state):
        super().__init__()
        self.state, self.items, self.sel, self.rows_by_path = state, [], set(), {}
        state.thumbs.loaded.connect(self._thumb_ready)

    def set_items(self, items):
        self.beginResetModel()
        self.items, self.rows_by_path = items, {}
        for r, (k, l) in enumerate(items):
            p = self.state.poster(k, l)
            if p:
                self.rows_by_path.setdefault(str(p), []).append(r)
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.items)

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        kind, label_ = self.items[index.row()]
        lib = self.state.libs[kind]
        if role == Qt.ItemDataRole.DisplayRole:
            return display_title(lib, label_)
        if role == ROLE_KIND:
            return kind
        if role == ROLE_LABEL:
            return label_
        if role == ROLE_SUB:
            return display_sub(lib, label_)
        if role == Qt.ItemDataRole.ToolTipRole:
            return tooltip(lib, label_)
        if role == ROLE_FAV:
            return lib.is_fav(label_)
        if role == ROLE_SEL:
            return (kind, label_) in self.sel
        if role == ROLE_PIX:
            p = lib.poster(label_)
            return self.state.thumbs.get(p) if p else None
        return None

    def touch(self, row):
        i = self.index(row)
        self.dataChanged.emit(i, i)

    def touch_all(self):
        if self.items:
            self.dataChanged.emit(self.index(0), self.index(len(self.items) - 1))

    def _thumb_ready(self, key):
        for r in self.rows_by_path.get(key, []):
            self.touch(r)


def star_path(cx, cy, r):
    pts = []
    for i in range(10):
        ang = -math.pi / 2 + i * math.pi / 5
        rad = r if i % 2 == 0 else r * 0.45
        pts.append(QPointF(cx + rad * math.cos(ang), cy + rad * math.sin(ang)))
    path = QPainterPath(pts[0])
    for p in pts[1:]:
        path.lineTo(p)
    path.closeSubpath()
    return path


def two_lines(fm, text, w):
    words, line, i = text.split(), "", 0
    while i < len(words) and fm.horizontalAdvance((line + " " + words[i]).strip()) <= w:
        line = (line + " " + words[i]).strip()
        i += 1
    if not line:
        return [fm.elidedText(text, Qt.TextElideMode.ElideRight, w)]
    rest = " ".join(words[i:])
    return [line] + ([fm.elidedText(rest, Qt.TextElideMode.ElideRight, w)] if rest else [])


SORTS = {
    # (title, title when the reverse button is on, key): each option has one natural direction that the button flips
    "video": (("Title (A–Z)", "Title (Z–A)", "az"), ("Released (newest first)", "Released (oldest first)", "year"),
              ("Rating (highest first)", "Rating (lowest first)", "rating"),
              ("Added (newest first)", "Added (oldest first)", "added"), ("Favorites first", "Favorites last", "favs")),
    "albums": (("Title (A–Z)", "Title (Z–A)", "az"), ("Artist (A–Z)", "Artist (Z–A)", "artist"),
               ("Released (newest first)", "Released (oldest first)", "year"),
               ("Plays (most first)", "Plays (least first)", "plays"),
               ("Added (newest first)", "Added (oldest first)", "added"),
               ("Color (rainbow)", "Color (wobniar)", "hue"),
               ("Color (dark to light)", "Color (light to dark)", "bright"), ("Favorites first", "Favorites last", "favs")),
    "images": (("Name (A–Z)", "Name (Z–A)", "az"), ("Added (newest first)", "Added (oldest first)", "added"),
               ("Color (rainbow)", "Color (wobniar)", "hue"),
               ("Color (dark to light)", "Color (light to dark)", "bright"), ("Favorites first", "Favorites last", "favs")),
}


HIDDEN_SORT = ("Hidden (latest first)", "Hidden (earliest first)", "hidden")      # offered on the Hidden / Duplicates tabs only


class CardDelegate(QStyledItemDelegate):
    PAD, GAP, TEXT_H = 8, 8, 54

    def __init__(self, square: bool, fit: bool = False):
        super().__init__()
        self.fit = fit                                             # fit = show the whole image inside the cell instead of filling it
        self.square, self.width, self.base = square, 170, 170     # width = actual card width, base = chosen size
        self.hover_row = -1                                        # the card under the mouse (set by the view)
        self._title_font = QFont()
        self._title_font.setPixelSize(13)
        self._title_font.setWeight(QFont.Weight.DemiBold)
        self._title_fm = QFontMetrics(self._title_font)
        self._sub_font = QFont()
        self._sub_font.setPixelSize(11)
        self._lines_cache, self._scaled = {}, OrderedDict()        # wrapped captions, poster pixmaps already scaled to the card

    def poster_h(self):
        return self.width if self.square else int(self.width * 1.5)

    def cell_size(self):
        return QSize(self.width + 2 * self.PAD, self.poster_h() + self.GAP + self.TEXT_H + 2 * self.PAD)

    def sizeHint(self, option, index):
        return self.cell_size()

    def poster_rect(self, cell):
        return QRect(cell.left() + self.PAD, cell.top() + self.PAD, self.width, self.poster_h())

    def caption_h(self, index):
        """Height the caption really needs (1-2 title lines, plus the small line when there is one)."""
        n = len(self.lines(index.data() or "", self.width - 4))
        return 17 * max(1, n) + (16 if index.data(ROLE_SUB) else 0)

    def lines(self, text, w):
        key = (text, w)
        out = self._lines_cache.get(key)
        if out is None:
            if len(self._lines_cache) > 4000:
                self._lines_cache.clear()
            out = self._lines_cache[key] = two_lines(self._title_fm, text, w - 3)     # a little slack: the painter's metrics can differ by a pixel or two
        return out

    def scaled(self, pm, size, mode):
        key = (pm.cacheKey(), size.width(), size.height(), mode)
        s = self._scaled.get(key)
        if s is None:
            s = pm.scaled(size, mode, Qt.TransformationMode.SmoothTransformation)
            self._scaled[key] = s
            while len(self._scaled) > 300:
                self._scaled.popitem(last=False)
        else:
            self._scaled.move_to_end(key)
        return s

    def hit_rect(self, cell, index=None):
        """The visible card (poster + the caption text); the padding and unused caption space belong to the empty space."""
        cap = self.caption_h(index) if index is not None else self.TEXT_H
        return QRect(cell.left() + self.PAD, cell.top() + self.PAD, self.width, self.poster_h() + self.GAP + cap)

    def star_rect(self, cell):
        pr = self.poster_rect(cell)
        return QRect(pr.right() - 36, pr.top() + 8, 28, 28)

    def paint(self, p: QPainter, opt, index):
        p.save()
        p.setRenderHints(QPainter.RenderHint.Antialiasing | QPainter.RenderHint.SmoothPixmapTransform | QPainter.RenderHint.TextAntialiasing)
        pr = self.poster_rect(opt.rect)
        shape = QPainterPath()
        shape.addRoundedRect(QRectF(pr), 7, 7)
        p.fillPath(shape, QColor(theme.SURFACE2))
        pm = index.data(ROLE_PIX)
        kind = index.data(ROLE_KIND)
        if pm is not None and not pm.isNull():
            p.setClipPath(shape)
            mode = Qt.AspectRatioMode.KeepAspectRatio if self.fit else Qt.AspectRatioMode.KeepAspectRatioByExpanding
            s = self.scaled(pm, pr.size(), mode)
            p.drawPixmap(pr.left() + (pr.width() - s.width()) // 2, pr.top() + (pr.height() - s.height()) // 2, s)
            p.setClipping(False)
        else:
            ic = icons.pixmap("image", theme.DIM, 28)
            p.drawPixmap(pr.center().x() - 14, pr.center().y() - 22, ic)
            f = QFont(p.font())
            f.setPixelSize(11)
            p.setFont(f)
            p.setPen(QColor(theme.DIM))
            p.drawText(QRect(pr.left(), pr.center().y() + 10, pr.width(), 18), Qt.AlignmentFlag.AlignCenter,
                       "loading..." if index.data(ROLE_PIX) is None and self._has_poster(index) else "no poster")
        hovered = index.row() == self.hover_row
        selected = index.data(ROLE_SEL)
        if selected:
            p.fillPath(shape, QColor(139, 108, 255, 60))
            p.setPen(QPen(QColor(theme.ACCENT), 3))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawRoundedRect(QRectF(pr).adjusted(1.5, 1.5, -1.5, -1.5), 6, 6)
            c = QRectF(pr.left() + 9, pr.top() + 9, 22, 22)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(theme.ACCENT))
            p.drawEllipse(c)
            p.setPen(QPen(QColor("white"), 2.2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawPolyline([QPointF(c.left() + 6, c.top() + 11.5), QPointF(c.left() + 9.5, c.top() + 15), QPointF(c.left() + 16, c.top() + 7.5)])
        elif hovered:
            p.setPen(QPen(QColor(255, 255, 255, 60), 2))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawRoundedRect(QRectF(pr).adjusted(1, 1, -1, -1), 6, 6)
        fav = index.data(ROLE_FAV)
        if fav or hovered:
            sr = self.star_rect(opt.rect)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(10, 12, 18, 170))
            p.drawEllipse(sr)
            sp = star_path(sr.center().x() + 0.5, sr.center().y() + 0.5, 8.5)
            col = QColor(theme.GOLD) if fav else QColor(255, 255, 255, 150)
            if fav:
                p.setPen(QPen(col, 1.6, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
                p.setBrush(col)
            else:
                p.setPen(QPen(col, 1.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
                p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawPath(sp)
        # ---- text
        tx, tw = pr.left() + 2, pr.width() - 4
        p.setFont(self._title_font)
        y = pr.bottom() + self.GAP
        p.setPen(QColor(theme.TEXT if selected else "#d5d9e6"))
        pfm = p.fontMetrics()
        for line in self.lines(index.data() or "", tw):
            if pfm.horizontalAdvance(line) > tw:               # measured with the painter itself, so nothing is ever clipped
                line = pfm.elidedText(line, Qt.TextElideMode.ElideRight, tw)
            p.drawText(QRect(tx, y, tw, 17), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, line)
            y += 17
        y += 1
        sub = index.data(ROLE_SUB)
        if sub:
            p.setFont(self._sub_font)
            p.setPen(QColor(theme.DIM))
            p.drawText(QRect(tx, y, tw, 15), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                       QFontMetrics(self._sub_font).elidedText(sub, Qt.TextElideMode.ElideRight, tw))
        p.restore()

    @staticmethod
    def _has_poster(index):
        return True


class CardView(QListView):
    cardClicked = Signal(QModelIndex, object)
    starClicked = Signal(QModelIndex)
    emptyClicked = Signal()
    zoomWheel = Signal(int)                                 # Ctrl + wheel: +1 per notch up (bigger), -1 per notch down

    def wheelEvent(self, e):
        if e.modifiers() & Qt.KeyboardModifier.ControlModifier:
            steps = e.angleDelta().y() / 120
            if steps:
                self.zoomWheel.emit(1 if steps > 0 else -1)
            e.accept()
            return
        super().wheelEvent(e)

    def __init__(self, delegate):
        super().__init__()
        self.card = delegate
        self.setViewMode(QListView.ViewMode.IconMode)
        self.setResizeMode(QListView.ResizeMode.Adjust)
        self.setMovement(QListView.Movement.Static)
        self.setSelectionMode(QListView.SelectionMode.NoSelection)
        self.setUniformItemSizes(True)
        self.setMouseTracking(True)
        self.setItemDelegate(delegate)
        self.setVerticalScrollMode(QListView.ScrollMode.ScrollPerPixel)
        self.verticalScrollBar().setSingleStep(48)
        self.setFrameShape(QListView.Shape.NoFrame)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)

    def apply_zoom(self):
        """Cards are at least the chosen size; the leftover width is shared out so every row fills the view."""
        d = self.card
        avail = max(1, self.width() - 2 * self.frameWidth() - 18)     # 18 = room for the scrollbar
        cols = max(1, avail // (d.base + 2 * d.PAD))
        d.width = max(60, avail // cols - 2 * d.PAD)
        if self.gridSize() != d.cell_size():
            self.setGridSize(d.cell_size())
            self.doItemsLayout()
        self.viewport().update()

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self.apply_zoom()

    def item_at(self, pos):
        """Index of the card under pos, or an invalid index over empty space (gaps, padding, below the last row)."""
        idx = self.indexAt(pos)
        if idx.isValid() and self.card.hit_rect(self.visualRect(idx), idx).contains(pos):
            return idx
        return QModelIndex()

    def _set_hover(self, row):
        if row != self.card.hover_row:
            self.card.hover_row = row
            self.viewport().update()

    def mouseMoveEvent(self, e):
        self._set_hover(self.item_at(e.position().toPoint()).row())
        super().mouseMoveEvent(e)

    def leaveEvent(self, e):
        self._set_hover(-1)
        super().leaveEvent(e)

    def mousePressEvent(self, e):
        if e.button() == Qt.MouseButton.LeftButton:
            pos = e.position().toPoint()
            idx = self.item_at(pos)
            if idx.isValid():
                if self.card.star_rect(self.visualRect(idx)).contains(pos):
                    self.starClicked.emit(idx)
                else:
                    self.cardClicked.emit(idx, e.modifiers())
            else:
                self.emptyClicked.emit()
            return
        super().mousePressEvent(e)


class MediaPage(QWidget):
    """kind=... shows one library; group=(kind, name) shows the members of one group (a group has one category)."""
    data_changed = Signal()
    groups_changed = Signal()
    group_deleted = Signal(str, object)
    group_renamed = Signal(str, str, str)
    log = Signal(str)
    cancel_sync = Signal()
    busy = Signal(bool, str)                                # the singles lookup is running (and what to call it)
    progress = Signal(int, int)                             # its loading line

    def __init__(self, state, kind=None, group=None, lazy=False):
        super().__init__()
        self.state, self.kind, self.group = state, kind, group
        self.cat = kind or group[0]                     # the category (shows / movies / albums) of everything on this page
        self.names = [] if kind else [group[1]] if isinstance(group[1], str) else list(group[1])
        self.lib = state.libs[self.cat]
        self.sel, self.last_row, self.last_on = set(), None, True
        self._sel_now, self._sel_history, self._sel_redo = frozenset(), [], []        # for Ctrl+Z
        self.model = ItemModel(state)
        self.model.sel = self.sel
        self.images = self.cat == "images"              # your own images: no metadata, sources or duplicates, so those controls go
        self.delegate = CardDelegate(square=self.cat in ("albums", "images"), fit=self.images)
        self.delegate.base = state.pref("zoom", 170)
        self.view = CardView(self.delegate)
        self.view.setModel(self.model)
        self.view.cardClicked.connect(self.on_card)
        self.view.starClicked.connect(self.on_star)
        self.view.customContextMenuRequested.connect(self.on_menu)
        self.view.emptyClicked.connect(self.clear_selection)

        # ------------------------------------------------ header
        self.icon_lbl = QLabel()
        self.title = label(self.lib.title if kind else "", "h1")
        if kind:
            self.icon_lbl.setPixmap(icons.pixmap(KIND_ICON[self.cat], theme.ACCENT, 24))
        else:
            self._show_names()
        self.count = label("", "chip")
        self.search = SearchBox("Search images..." if self.images else "Search title, genre, country, creator...")
        self.search.setMinimumWidth(330)
        self.search.setMaximumWidth(460)
        self._search_timer = QTimer(self)                         # wait for a pause in typing instead of filtering on every key
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(120)
        self._search_timer.timeout.connect(self.refresh)
        self.search.textChanged.connect(lambda *_: self._search_timer.start())
        head = QHBoxLayout()
        head.setSpacing(12)
        head.addWidget(self.icon_lbl)
        head.addWidget(self.title)
        head.addWidget(self.count)
        head.addStretch(3)
        self.zoom_box = self._zoom_box()
        head.addWidget(self.zoom_box)
        head.addWidget(self.search, 1)
        if kind and not self.images:
            self.dup_btn = button("Resolve duplicates", "layers", tip="Find items that exist more than once (editions, with / without a year) and merge them")
            self.dup_btn.clicked.connect(self.merge_duplicates)
            head.addWidget(self.dup_btn)
        if kind == "albums":
            self.single_btn = button("Resolve singles", "disc", tip="Find singles that are on an album you already have, and hide them")
            self.single_btn.clicked.connect(self.resolve_singles)
            head.addWidget(self.single_btn)
        if kind and self.images:
            add = button("Add images", "plus", tip="Add image files (you can also drop files or folders onto this page)")
            add.clicked.connect(self.add_images_dialog)
            head.addWidget(add)
        elif kind:
            add = button("Add", "plus", tip="Add an item by hand")
            add.clicked.connect(self.add_item)
            head.addWidget(add)
            lf = button("", "external", "icon", "Show the list as a txt file (hidden items left out)")
            lf.clicked.connect(self.open_list_file)
            head.addWidget(lf)
        else:
            several = len(self.names) > 1
            for ic, fn, tip in (("edit", self.rename_group, "Rename group"),
                                ("external", self.open_group_file, "Show the groups' txt file" if several else "Show the group's txt file"),
                                ("trash", self.delete_group, "Delete groups" if several else "Delete group")):
                if several and ic == "edit":
                    continue
                b = button("", ic, "icon", tip)
                b.clicked.connect(fn)
                head.addWidget(b)

        # ------------------------------------------------ toolbar (wraps when narrow)
        tabs = [("All", "all"), ("Favorites", "favs"), ("Selected", "sel"), ("No poster", "nopic"), ("Hidden", "hidden"), ("Duplicates", "dups")]
        if self.images:                                           # every image has its file, and nothing makes duplicates of them
            tabs = [t for t in tabs if t[1] not in ("nopic", "dups")]
        if self.cat == "albums":
            tabs.append(("Singles", "singles"))                   # singles hidden because an album of yours has their songs
        self.mode = Segmented(tabs, "all")
        self.mode.set_value(getattr(state, "tab", "all"), emit=False)     # the tab is shared by every page
        self.mode.changed.connect(lambda v: setattr(state, "tab", v))
        self.mode.changed.connect(self.refresh)
        bar = QWidget()
        flow = FlowLayout(bar, 8)
        flow.addWidget(self.mode)
        self.sort_cb = QComboBox()
        self.sort_cb.setMinimumWidth(150)
        self.sort_names = tuple(sorted(SORTS[self.cat if self.cat in ("albums", "images") else "video"], key=self._sort_rank))   # alphabetical
        for text, _, key in self.sort_names:
            self.sort_cb.addItem(text, key)
        self.sort_cb.setCurrentIndex(self.sort_cb.findData("az"))                   # Title is the default
        self.sort_cb.setToolTip("Sort order")
        self.sort_cb.currentIndexChanged.connect(self.refresh)
        self._sort_picked = self.sort_cb.currentData()
        self.sort_cb.activated.connect(self._sort_activated)
        flow.addWidget(self.sort_cb)
        self.reverse_btn = Btn("", "sort", "toggle", "Reverse the sort order", size=16, pad=0, color=theme.TEXT)    # the icon keeps its color when on
        self.reverse_btn.setCheckable(True)
        self.reverse_btn.setFixedWidth(theme.HEIGHT + 2)
        self.reverse_btn.setChecked(state.reverse_sort)
        self.reverse_btn.toggled.connect(self._reverse_toggled)
        state.reverse_changed.connect(self._reverse_from_other)
        self._resort = False
        self._label_sorts(state.reverse_sort)
        flow.addWidget(self.reverse_btn)
        self.facets = {}
        for facet in (() if self.images else ("genre", "country", "language")):
            cb = SearchCombo()
            cb.setMinimumWidth(140)
            cb.currentIndexChanged.connect(self.refresh)
            self.facets[facet] = cb
            flow.addWidget(cb)
        self.group_cb = QComboBox()
        self.group_cb.setMinimumWidth(140)
        self.group_cb.currentIndexChanged.connect(self.refresh)
        if kind:
            flow.addWidget(self.group_cb)

        # ------------------------------------------------ body (wall + empty state)
        self.empty = label("", "muted", wrap=True)
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.stack = QStackedLayout()
        self.setAcceptDrops(self.images)                  # image files can be dropped onto the page
        self.view.setParent(self)                         # parentless widgets that get shown flash up as tiny windows at start
        self.empty.setParent(self)
        self.stack.addWidget(self.view)
        self.stack.addWidget(self.empty)

        # ------------------------------------------------ action bar: count + clear, then the actions, all on the left
        self.info = label("", "muted")
        self.btn_all = button("Select all", "check", tip="Select / unselect everything currently shown")
        self.btn_fav = button("Favorite", "star", tip="Toggle favorite for the selected items")
        self.btn_group = button("Add to group", "folder", tip="Add the selected items to a group")
        self.btn_unlink = button("Remove from group", "minus-circle",
                                 tip=f"Remove the selected items from {'these groups' if len(self.names) > 1 else 'this group'}")
        self.btn_hide = button("Hide", "eye-off", tip="Hide the selected items (or show them again)")
        self.btn_remove = button("Remove", "trash", "danger", "Remove the selected items")
        self.btn_hide.clicked.connect(self.toggle_hide_selected)
        self.btn_remove.clicked.connect(lambda: self.remove_many([l for _, l in self.selected()]))
        self.btn_fav.clicked.connect(self.toggle_fav_selected)
        self.btn_group.clicked.connect(self.group_menu)
        self.btn_unlink.clicked.connect(self.remove_from_group)
        self.btn_all.clicked.connect(self.toggle_select_all)
        sc = QShortcut(QKeySequence.StandardKey.SelectAll, self)       # Ctrl+A (a text field that has focus keeps its own select-all)
        sc.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        sc.activated.connect(self.select_all)
        undo = QShortcut(QKeySequence.StandardKey.Undo, self)          # Ctrl+Z: back to the previous selection
        undo.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        undo.activated.connect(self.undo_selection)
        redo = QShortcut(QKeySequence.StandardKey.Redo, self)          # Ctrl+Y / Ctrl+Shift+Z
        redo.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        redo.activated.connect(lambda: self.undo_selection(redo=True))
        hide = QShortcut(QKeySequence(Qt.Key.Key_Delete), self)         # Delete hides the selected items, Shift+Delete removes them (asks first)
        hide.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        hide.activated.connect(lambda: self.set_hidden([l for _, l in self.selected()], True) if self.sel else None)
        rm = QShortcut(QKeySequence("Shift+Delete"), self)
        rm.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        rm.activated.connect(lambda: self.remove_many([l for _, l in self.selected()]) if self.sel else None)
        for keys, step in (("Ctrl++", 1), ("Ctrl+=", 1), ("Ctrl+-", -1), ("Ctrl+0", 0)):      # item size, like a browser's zoom
            zs = QShortcut(QKeySequence(keys), self)
            zs.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
            zs.activated.connect(lambda step=step: self.zoom_by(step))
        self.view.zoomWheel.connect(self.zoom_by)
        self.btn_unlink.setParent(self)
        self.btn_unlink.setVisible(bool(group))
        actions = QWidget()
        actions.setObjectName("bar")
        self.actions_bar = actions
        ah = self.ah = QHBoxLayout(actions)
        ah.setContentsMargins(24, 12, 24, 12)
        ah.setSpacing(8)
        self.status = StatusLabel()
        self.cancel_btn = Btn("", "x", "ghost", "Cancel the sync", size=14, height=28, pad=0)
        self.cancel_btn.setFixedSize(28, 28)
        self.cancel_btn.clicked.connect(self.cancel_sync)
        self.cancel_btn.hide()
        ah.addWidget(self.cancel_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        ah.addWidget(self.status, 1, Qt.AlignmentFlag.AlignVCenter)                    # latest message (sync, saved, favorites...) on the left
        self.clear_btn = Btn("", "x", "ghost", "Deselect all", size=14, height=24, pad=0)      # next to the selected count
        self.clear_btn.setFixedSize(24, 24)
        self.clear_btn.clicked.connect(self.clear_selection)
        self.clear_btn.hide()
        count = QHBoxLayout()                                    # the count with its X right beside it
        count.setContentsMargins(0, 0, 0, 0)
        count.setSpacing(0)
        count.addWidget(self.info)
        count.addWidget(self.clear_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        ah.addLayout(count)
        ah.addSpacing(8)
        for b in (self.btn_all, self.btn_fav, self.btn_group, self.btn_unlink, self.btn_hide, self.btn_remove):
            ah.addWidget(b)
        self.compact = False

        body = QVBoxLayout()
        body.setContentsMargins(24, 20, 6, 0)            # the scrollbar sits close to the window edge
        body.setSpacing(16)
        top = QVBoxLayout()                              # header and filter bar keep the full right margin
        top.setContentsMargins(0, 0, 18, 0)
        top.setSpacing(16)
        top.addLayout(head)
        top.addWidget(bar)
        body.addLayout(top)
        body.addLayout(self.stack, 1)
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        root.addLayout(body, 1)
        root.addWidget(actions)
        self.view.apply_zoom()
        self.lazy = lazy                                  # lazy: the first reload waits until the page is shown
        if not lazy:
            self.reload()

    def _zoom_box(self):
        box = QWidget()
        h = QHBoxLayout(box)
        h.setContentsMargins(0, 0, 4, 0)
        h.setSpacing(8)
        small, big = QLabel(), QLabel()
        small.setPixmap(icons.pixmap("grid", theme.DIM, 14))
        big.setPixmap(icons.pixmap("grid", theme.DIM, 20))
        zoom = QSlider(Qt.Orientation.Horizontal)
        zoom.setRange(60, 260)
        zoom.setValue(self.delegate.base)
        zoom.setFixedSize(100, 34)
        zoom.setToolTip("Image size" if self.images else "Poster size")
        zoom.valueChanged.connect(self.set_zoom)
        self.zoom = zoom
        self.state.zoom_changed.connect(self._zoom_from_other)
        for w in (small, zoom, big):
            h.addWidget(w)
        return box

    def _show_names(self):
        several = len(self.names) > 1
        color = theme.ACCENT if several else self.state.group_color(self.cat, self.names[0])
        self.icon_lbl.setPixmap(icons.pixmap("folder", color, 24))
        self.title.setText(f"{len(self.names)} groups" if several else self.names[0])
        self.title.setToolTip(self._listed(30) if several else "")

    def _listed(self, limit):
        more = len(self.names) - limit
        return "\n".join(self.names[:limit]) + (f"\nand {more} more" if more > 0 else "")

    def set_names(self, names):
        if list(names) == self.names:
            return
        self.names = list(names)
        self.last_row = None
        self._drop_gone()
        self._sel_now = frozenset(self.sel)
        self._sel_history.clear()
        self._sel_redo.clear()
        self._show_names()

    def members(self):
        return list(dict.fromkeys(l for name in self.names for l in self.state.groups.members(self.cat, name)))

    # ------------------------------------------------------------ source of items
    def all_items(self, hidden=False, dups=False, single=False):
        """The items of this page. Normally the shown ones; hidden=True gives the ones you hid yourself; dups=True gives
        the ones the duplicates dialog hid; single=True the ones hidden because they are a single of an album."""
        have = set(self.lib.items)
        names = self.lib.items if self.kind else [l for l in self.members() if l in have]
        auto = {norm_key(l) for l in editions.load_dup_hidden(self.cat)} if self.lib.hidden else set()   # hidden by the duplicates dialog
        lone = singles.hidden_keys(self.cat) if (self.cat == "albums" and self.lib.hidden) else set()    # hidden as singles
        if single:
            return [(self.cat, l) for l in names if self.lib.is_hidden(l) and norm_key(l) in lone]
        if dups:
            return [(self.cat, l) for l in names if self.lib.is_hidden(l) and norm_key(l) in auto and norm_key(l) not in lone]
        if hidden:
            return [(self.cat, l) for l in names if self.lib.is_hidden(l) and norm_key(l) not in auto and norm_key(l) not in lone]
        return [(self.cat, l) for l in names if not self.lib.is_hidden(l)]

    def reload(self):
        """Re-read everything (after sync, rename, group changes...)."""
        if self.group:
            self._show_names()
        self._drop_gone()
        self.reload_facets()
        self.refresh()

    def _drop_gone(self):
        self.sel &= set(self.all_items()) | set(self.all_items(hidden=True)) | set(self.all_items(dups=True)) | set(self.all_items(single=True))     # gone items drop out; filtered / hidden ones stay

    def reload_facets(self):
        labels = [l for _, l in self.all_items()]
        for facet, cb in self.facets.items():
            cur = cb.currentData()
            cb.blockSignals(True)
            cb.clear()
            cb.addItem({"genre": "Any genre", "country": "Any country", "language": "Any language"}[facet], ALL)
            for name, n in sorted(self.lib.meta.facet_counts(labels, facet).items(), key=lambda kv: (-kv[1], kv[0])):
                cb.addItem(f"{name}  ({n})", name)
            cb.setCurrentIndex(max(0, cb.findData(cur)))
            cb.blockSignals(False)
            cb.refit()
        if self.kind:
            cur = self.group_cb.currentData()
            self.group_cb.blockSignals(True)
            self.group_cb.clear()
            self.group_cb.addItem("Any group", ALL)
            for n in self.state.groups.names(self.cat):
                self.group_cb.addItem(n, n)
            self.group_cb.setCurrentIndex(max(0, self.group_cb.findData(cur)))
            self.group_cb.blockSignals(False)

    # ------------------------------------------------------------ filtering
    def matches(self, label, text):
        """Search the name you see (a kept / renamed title), not the original label it was merged or renamed from."""
        t = fold(text)
        shown = display_title(self.lib, label)
        if t in fold(shown) or (self.cat == "albums" and t in fold(display_sub(self.lib, label))):
            return True
        custom = bool(self.lib.meta.get(label).get("name"))            # a name you chose: the original label is not searched
        return self.lib.meta.matches(label, text, by_label=not custom)

    def visible(self):
        text, mode = self.search.text().strip(), self.mode.value
        want = {f: cb.currentData() for f, cb in self.facets.items() if cb.currentData() not in (None, ALL)}
        members = None
        if self.kind and self.group_cb.currentData() not in (None, ALL):
            members = set(self.state.groups.members(self.cat, self.group_cb.currentData()))
        out = []
        for kind, l in self.all_items(hidden=mode == "hidden", dups=mode == "dups", single=mode == "singles"):
            if text and not self.matches(l, text):
                continue
            if mode == "favs" and not self.lib.is_fav(l):
                continue
            if mode == "sel" and (kind, l) not in self.sel:
                continue
            if mode == "nopic" and self.lib.has_poster(l):
                continue
            if members is not None and l not in members:
                continue
            if any(v not in self.lib.meta.values(l, f) for f, v in want.items()):
                continue
            out.append((kind, l))
        return self.sorted_items(out)

    def sorted_items(self, items):
        key = self.sort_cb.currentData() or "az"
        rev = self.reverse_btn.isChecked()                  # flips the natural direction of the chosen sort
        meta = self.lib.meta
        name = lambda it: (display_title(self.lib, it[1]).casefold(), display_sub(self.lib, it[1]).casefold())   # the title you see, then artist
        items = sorted(items, key=name)                     # ties keep A-Z order (every sort below is stable)

        def num(l, field):
            try:
                return float(meta.get(l).get(field))
            except (TypeError, ValueError):
                return None

        def by(field):
            # highest first (lowest first when reversed); missing values always go last
            have = [it for it in items if num(it[1], field) is not None]
            rest = [it for it in items if num(it[1], field) is None]
            have.sort(key=lambda it: num(it[1], field), reverse=not rev)
            return have + rest

        if key == "favs":
            return sorted(items, key=lambda it: not self.lib.is_fav(it[1]), reverse=rev)
        if key == "artist":
            return sorted(items, key=lambda it: ((meta.get(it[1]).get("creators") or ["~"])[0].casefold(), it[1].casefold()), reverse=rev)
        if key == "year":
            return by("year")
        if key == "hidden":                                 # items hidden before this was recorded have no time and go last
            return by("hidden_at")
        if key in ("hue", "bright"):                        # by cover color; the colors are worked out in parallel once, then cached
            QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
            try:
                covers.warm_colors(self.lib)
            finally:
                QApplication.restoreOverrideCursor()
            return sorted(items, key=lambda it: covers.color_key(self.lib, it[1], key), reverse=rev)
        if key == "added":
            def added(it):                                  # when it joined the library; older items fall back to their poster's date
                t = meta.get(it[1]).get("added")
                if not t:
                    p = self.lib.poster(it[1])
                    try:
                        t = p.stat().st_mtime if p else 0
                    except OSError:
                        t = 0
                return t
            return sorted(items, key=added, reverse=not rev)
        if key == "rating":
            return by("rating")
        if key == "plays":
            return by("playcount")
        return items[::-1] if rev else items

    def _sort_rank(self, sort):
        """Menu order: alphabetical, except that Title comes first (and Artist second, for albums)."""
        text, _, key = sort
        first = ("az", "artist").index(key) if key in ("az", "artist") else 2
        return first, text.casefold()

    def _label_sorts(self, on):
        names = {key: (text, reversed_text) for text, reversed_text, key in self.sort_names + (HIDDEN_SORT,)}
        for i in range(self.sort_cb.count()):                                # the titles describe the direction now in use
            text, reversed_text = names[self.sort_cb.itemData(i)]
            self.sort_cb.setItemText(i, reversed_text if on else text)

    def _sort_activated(self, index):
        """Picking the sort that is already active flips its direction (same as the reverse button)."""
        key = self.sort_cb.itemData(index)
        if key == self._sort_picked:
            self.reverse_btn.toggle()
        self._sort_picked = key

    def _sync_hidden_sort(self):
        """'Hidden (latest first)' only exists on the tabs that list hidden items."""
        want = self.mode.value in ("hidden", "dups", "singles")
        at = self.sort_cb.findData("hidden")
        if want and at < 0:
            ranks = {key: self._sort_rank((text, None, key)) for text, _, key in self.sort_names}   # natural labels give the place
            at_rank = self._sort_rank(HIDDEN_SORT)
            pos = sum(ranks[self.sort_cb.itemData(i)] < at_rank for i in range(self.sort_cb.count()))
            self.sort_cb.blockSignals(True)
            self.sort_cb.insertItem(pos, HIDDEN_SORT[0], "hidden")
            self.sort_cb.blockSignals(False)
            self._label_sorts(self.reverse_btn.isChecked())
        elif not want and at >= 0:
            self.sort_cb.blockSignals(True)
            if self.sort_cb.currentIndex() == at:
                self.sort_cb.setCurrentIndex(self.sort_cb.findData("az"))
                self._sort_picked = "az"
            self.sort_cb.removeItem(at)
            self.sort_cb.blockSignals(False)

    def _reverse_toggled(self, on):
        self._label_sorts(on)
        self.refresh()
        if self.state.reverse_sort != on:                   # the button is shared by every page
            self.state.reverse_sort = on
            self.state.reverse_changed.emit(on)

    def _reverse_from_other(self, on):
        if on == self.reverse_btn.isChecked():
            return
        self.reverse_btn.blockSignals(True)
        self.reverse_btn.setChecked(on)
        self.reverse_btn.blockSignals(False)
        self.reverse_btn._paint()
        self._label_sorts(on)
        if self.isVisible():
            self.refresh()
        else:
            self._resort = True                             # sorted when the page is next shown

    def showEvent(self, e):
        super().showEvent(e)
        if self._resort:
            self._resort = False
            self.refresh()

    def refresh(self, *_):
        in_dups = self.mode.value == "dups"
        self._sync_hidden_sort()
        if hasattr(self, "single_btn") and not getattr(self, "_singles_job", None):
            self.single_btn.setText("Edit singles" if self.mode.value == "singles" else "Resolve singles")
        if hasattr(self, "dup_btn"):
            self.dup_btn.setText("Edit duplicates" if in_dups else "Resolve duplicates")
            self.dup_btn.setToolTip("Change which copy is kept for every duplicate, including the ones already resolved" if in_dups
                                    else "Find items that exist more than once (editions, with / without a year) and merge them")
        items = self.visible()
        self.model.set_items(items)
        total = len(self.all_items(hidden=self.mode.value == "hidden", dups=self.mode.value == "dups", single=self.mode.value == "singles"))
        self.count.setText(f"{len(items)} of {total}" if len(items) != total else f"{total}")
        if not items:
            if self.mode.value == "hidden" and total == 0:
                self.empty.setText("No hidden items.\nRight-click an item and choose Hide to tuck it away.")
            elif self.mode.value == "dups" and total == 0:
                self.empty.setText("No hidden duplicates.")
            elif self.mode.value == "singles" and total == 0:
                self.empty.setText("No hidden singles.\nResolve singles finds singles that are on an album you already have.")
            elif total == 0 and self.images:
                self.empty.setText("No images yet.\nUse Add images, or drop image files here." if self.kind else
                                   "No images in this group yet.\nSelect images in Images and choose Add to group, or drop files here.")
            elif total == 0:
                self.empty.setText("No items yet." + ("\nPress Sync to import from your sources, or use Add." if self.kind else
                                                       f"\nSelect titles in {self.lib.title} and choose Add to group."))
            else:
                self.empty.setText("Nothing matches the current filters.")
        self.stack.setCurrentIndex(0 if items else 1)
        self.update_bar()

    def set_zoom(self, w):
        if w == self.delegate.base:
            return
        self.delegate.base = w
        self.view.apply_zoom()
        self.state.set_pref("zoom", w)
        self.state.zoom_changed.emit(w)

    def zoom_by(self, step):
        """Ctrl +/- / Ctrl + wheel change the poster size; Ctrl+0 (step 0) goes back to the default."""
        self.zoom.setValue(170 if step == 0 else min(self.zoom.maximum(), max(self.zoom.minimum(), self.zoom.value() + 10 * step)))

    def _zoom_from_other(self, w):
        if w != self.delegate.base:
            self.zoom.setValue(w)                 # moves the slider, which resizes this page too

    # ------------------------------------------------------------ action bar
    def selected(self):
        """Everything selected, including items the current filters / tab hide: they stay selected."""
        return sorted(self.sel, key=lambda m: sort_key(m[1])) if self.sel else []

    def _label(self, btn, text, icon=None):
        btn.setText("" if self.compact else text)
        if icon:
            btn.set_icon_name(icon)

    def undo_selection(self, redo=False):
        src, dst = (self._sel_redo, self._sel_history) if redo else (self._sel_history, self._sel_redo)
        if not src:
            return
        dst.append(self._sel_now)
        prev = src.pop()
        self._sel_now = prev
        self.sel.clear()
        self.sel.update(prev)
        if self.mode.value == "sel":
            self.refresh()
        self.model.touch_all()
        self.update_bar()

    def update_bar(self):
        now = frozenset(self.sel)
        if now != self._sel_now:                      # every selection change passes through here: remember the old one
            self._sel_history.append(self._sel_now)
            self._sel_redo.clear()                    # a new change ends the redo chain
            del self._sel_history[:-50]
            self._sel_now = now
        n, shown = len(self.sel), len(self.model.items)
        self.info.setText(f"{n} selected" if n else f"{shown} shown")
        self.info.setToolTip(f"Click {'images' if self.images else 'posters'} to select (shift-click for a range), click the star to favorite")
        for b in (self.btn_fav, self.btn_group, self.btn_unlink, self.btn_hide, self.btn_remove):
            b.setEnabled(n > 0)
        self.btn_all.setEnabled(shown > 0)
        sel = self.selected()
        self._fav_state = bool(sel) and all(self.lib.is_fav(l) for _, l in sel)
        self._all_selected = shown > 0 and set(self.model.items) <= self.sel
        self.clear_btn.setVisible(n > 0 and not self._all_selected)      # "Unselect all" already does it then
        self._label(self.btn_fav, "Unfavorite" if self._fav_state else "Favorite")
        self._label(self.btn_all, "Unselect all" if self._all_selected else "Select all", "x" if self._all_selected else "check")
        self._label(self.btn_group, "Add to group")
        self._label(self.btn_unlink, "Remove from groups" if len(self.names) > 1 else "Remove from group")
        all_hidden = bool(sel) and all(self.lib.is_hidden(l) for _, l in sel)
        self._label(self.btn_hide, "Unhide" if all_hidden else "Hide", "eye" if all_hidden else "eye-off")
        self._label(self.btn_remove, "Remove")

    def set_syncing(self, busy):
        self.cancel_btn.setVisible(busy)
        left = 24
        if busy:                                         # the X icon sits as far from the left edge as from the top / bottom
            gap = (self.actions_bar.sizeHint().height() - 14) / 2
            left = max(8, round(gap - (self.cancel_btn.width() - 14) / 2))
        self.ah.setContentsMargins(left, 12, 24, 12)

    def set_status(self, text):
        self.status.set_message(text)

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self.zoom_box.setVisible(self.width() >= 1000)           # make room for the search field on narrow windows
        wide = self.width() >= 900
        self.search.setMinimumWidth(330 if wide else 180)
        self.search.edit.setPlaceholderText("Search title, genre, country, creator..." if wide else "Search...")
        compact = self.width() < 760
        if compact != self.compact:
            self.compact = compact
            self.update_bar()

    # ------------------------------------------------------------ selection / favorites
    def on_card(self, idx, mods):
        row, item = idx.row(), (idx.data(ROLE_KIND), idx.data(ROLE_LABEL))
        if mods & Qt.KeyboardModifier.ShiftModifier and self.last_row is not None:
            a, b = sorted((self.last_row, row))
            span = set(self.model.items[a:b + 1])
            if self.last_on:                                  # the range follows what the last plain click did
                self.sel |= span
            else:
                self.sel -= span
                if self.mode.value == "sel":
                    self.refresh()
        else:
            self.sel.symmetric_difference_update({item})
            self.last_row, self.last_on = row, item in self.sel
        self.model.touch_all()
        self.update_bar()

    def select_all(self):
        self.sel |= set(self.model.items)
        self.model.touch_all()
        self.update_bar()

    def toggle_select_all(self):
        shown = set(self.model.items)
        if shown and shown <= self.sel:
            self.sel -= shown
            if self.mode.value == "sel":
                self.refresh()
        else:
            self.sel |= shown
        self.model.touch_all()
        self.update_bar()

    def clear_selection(self):
        self.sel.clear()
        if self.mode.value == "sel":
            self.refresh()
        self.model.touch_all()
        self.update_bar()

    def on_star(self, idx):
        label_ = idx.data(ROLE_LABEL)
        self.lib.set_fav(label_, not self.lib.is_fav(label_))
        self.lib.save()
        self.model.touch(idx.row())
        self.update_bar()
        self._self_updated = self.mode.value != "favs" and (self.sort_cb.currentData() != "favs")   # current already, unless the filter / sort depends on favorites
        self.data_changed.emit()

    def toggle_fav_selected(self):
        sel = self.selected()
        value = not self._fav_state
        if len(sel) > 1:                                # changing many at once is easy to do by accident: confirm
            if not confirm(self, "Favorites", f"{'Add' if value else 'Remove'} {len(sel)} items {'to' if value else 'from'} your favorites?", "Yes"):
                return
        for _, l in sel:
            self.lib.set_fav(l, value)
        self.lib.save()
        self.log.emit(f"{len(sel)} item(s) {'added to' if value else 'removed from'} favorites")
        self.refresh()
        self.data_changed.emit()

    def toggle_hide_selected(self):
        labels = [l for _, l in self.selected()]
        if labels:
            self.set_hidden(labels, not all(self.lib.is_hidden(l) for l in labels))

    # ------------------------------------------------------------ groups (each belongs to this page's category)
    def _ask_group(self, text=""):
        return ask_text(self, "New group", f"Group name in {self.lib.title} (e.g. Sci-fi, Horror night):", text, "Create")

    def group_menu(self):
        menu = QMenu(self)
        own = self.names[0] if len(self.names) == 1 else None
        names = [n for n in self.state.groups.names(self.cat) if n != own]
        for name in names:
            menu.addAction(icons.icon("folder", self.state.group_color(self.cat, name), 16), name, lambda n=name: self.add_to_group(self.selected(), n))
        if names:
            menu.addSeparator()
        menu.addAction(icons.icon("plus", theme.MUTED, 16), "New group...", lambda: self.add_to_group(self.selected(), None))
        menu.exec(self.btn_group.mapToGlobal(QPointF(0, -menu.sizeHint().height() - 6).toPoint()))

    def add_to_group(self, items, name):
        name = name or self._ask_group()
        if name and items:
            n = self.state.add_group(self.cat, name, [l for _, l in items])
            self.log.emit(f"Group '{name}': +{n} item(s)")
            self.groups_changed.emit()

    def remove_from_group(self):
        sel = self.selected()
        if sel and self.group:
            self._unlink([l for _, l in sel])

    def _unlink(self, labels):
        if len(self.names) > 1 and not confirm(self, "Remove from groups", f"Remove {len(labels)} item(s) from all of these "
                                               f"{len(self.names)} groups?\n\n{self._listed(10)}", "Remove", danger=True):
            return
        with self.lib.batch():
            for name in self.names:
                self.state.groups.remove_items(self.cat, name, labels)
        self.sel.clear()
        self.groups_changed.emit()
        self.reload()

    def rename_group(self):
        new = ask_text(self, "Rename group", f"New name for the group ‘{self.group[1]}’ (the items in it are not changed):", self.group[1], "Rename")
        if new and new != self.group[1]:
            if self.state.groups.rename(self.cat, self.group[1], new):
                self.group_renamed.emit(self.cat, self.group[1], new)
            else:
                notify(self, "Rename group", "A group with that name already exists.")

    def delete_group(self):
        names = list(self.names)
        title, what = "Delete group", f"the group '{names[0]}'?"
        if len(names) > 1:
            title, what = "Delete groups", f"these {len(names)} groups?\n\n{self._listed(10)}\n"
        if confirm(self, title, f"Delete {what}\nThe items themselves are not touched.", "Delete", danger=True):
            with self.lib.batch():
                for name in names:
                    self.state.groups.delete(self.cat, name)
            self.group_deleted.emit(self.cat, names)

    def open_list_file(self):
        """A txt with the items you see (hidden ones left out), written next to the library's data."""
        import os
        path = self.lib.json_path.with_name("shown.txt")
        lines = [f"{display_sub(self.lib, l)} - {display_title(self.lib, l)}" if self.cat == "albums" and display_sub(self.lib, l)
                 else display_title(self.lib, l) for l in self.lib.shown_items()]            # the names you see, renames included
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        os.startfile(path)

    def open_group_file(self):
        import os
        path = self.lib.json_path.with_name(f"group_{safe_filename(self.title.text())}.txt")       # a readable copy of the group
        path.write_text("\n".join(self.members()) + "\n", encoding="utf-8")
        os.startfile(path)

    # ------------------------------------------------------------ hand-off to the collage page
    def current_picks(self):
        """What a collage started from this page should contain: the selection, otherwise everything shown."""
        items = self.selected() or list(self.model.items)
        what = f"{len(self.sel)} selected in {self.title.text()}" if self.sel else f"{len(items)} shown in {self.title.text()}"
        return items, what

    # ------------------------------------------------------------ context menu / item management
    def on_menu(self, pos):
        idx = self.view.item_at(pos)
        if not idx.isValid():
            return                                          # right click on empty space leaves the selection alone
        target = (idx.data(ROLE_KIND), idx.data(ROLE_LABEL))
        if target in self.sel and len(self.sel) > 1:        # right click inside a multi-selection acts on all of it
            items = self.selected()
        else:                                               # on anything else it selects just that item first
            if self.sel != {target}:
                self.sel.clear()
                self.sel.add(target)
                self.model.touch_all()
                self.update_bar()
            items = [target]
        labels = [l for _, l in items]
        many = len(items) > 1
        menu = QMenu(self)
        all_fav = all(self.lib.is_fav(l) for l in labels)
        menu.addAction(icons.icon("star", theme.GOLD if not all_fav else theme.MUTED, 16, filled=not all_fav),
                       ("Remove from favorites" if all_fav else "Add to favorites") + (f" ({len(items)})" if many else ""),
                       lambda: self.set_favs(labels, not all_fav))
        hid = all(self.lib.is_hidden(l) for l in labels)
        menu.addAction(icons.icon("eye" if hid else "eye-off", theme.MUTED, 16),
                       ("Unhide" if hid else "Hide") + (f" ({len(items)})" if many else ""),
                       lambda: self.set_hidden(labels, not hid))
        if many and not self.images:
            menu.addAction(icons.icon("layers", theme.MUTED, 16), f"Mark {len(items)} as duplicates", lambda: self.mark_duplicates(labels))
        if self.cat == "albums":
            known = singles.single_keys("albums") | singles.hidden_keys("albums")
            if not all(norm_key(l) in known for l in labels):
                menu.addAction(icons.icon("layers", theme.MUTED, 16), "Mark as single of an album..." + (f" ({len(items)})" if many else ""),
                               lambda: self.mark_single(labels))
            if any(norm_key(l) in known for l in labels):
                menu.addAction(icons.icon("minus-circle", theme.MUTED, 16), "Not a single", lambda: self.unmark_single(labels))
        sub = menu.addMenu(icons.icon("folder", theme.MUTED, 16), "Add to group")
        for name in self.state.groups.names(self.cat):
            sub.addAction(name, lambda n=name: self.add_to_group(items, n))
        sub.addAction("New group...", lambda: self.add_to_group(items, None))
        if self.group:
            where = f"these {len(self.names)} groups" if len(self.names) > 1 else f"'{self.names[0]}'"
            menu.addAction(icons.icon("minus-circle", theme.MUTED, 16), f"Remove from {where}", lambda: self._unlink(labels))
        menu.addSeparator()
        if not many:
            menu.addAction(icons.icon("image", theme.MUTED, 16), "Replace image..." if self.images else "Replace poster...",
                           lambda: self.replace_poster(labels[0]))
            menu.addAction(icons.icon("edit", theme.MUTED, 16), "Rename...", lambda: self.rename(labels[0]))
            if not self.images:
                menu.addAction(icons.icon("tag", theme.MUTED, 16), "Edit metadata...", lambda: self.edit_metadata(labels[0]))
        gone = "Remove" if self.images else "Remove from list"
        menu.addAction(icons.icon("trash", theme.DANGER, 16), f"{gone.replace('Remove', 'Remove ' + str(len(items)))}" if many else gone,
                       lambda: self.remove_many(labels))
        menu.exec(self.view.viewport().mapToGlobal(pos))

    def set_favs(self, labels, value):
        if len(labels) > 1 and not confirm(self, "Favorites", f"{'Add' if value else 'Remove'} {len(labels)} items {'to' if value else 'from'} your favorites?", "Yes"):
            return
        for l in labels:
            self.lib.set_fav(l, value)
        self.lib.save()
        self.refresh()
        self.data_changed.emit()

    def mark_duplicates(self, labels):
        """The selected items are the same one: add them as a set and open the duplicates dialog to pick which to keep."""
        editions.mark_duplicates(self.cat, labels)
        self.sel.clear()
        self.model.touch_all()
        self.update_bar()
        self.merge_duplicates()

    def mark_single(self, labels):
        """The selected titles are singles / EPs of albums you have: pick which album(s) hold their songs. They are then
        duplicates of those albums (hidden while one is in the library). With no other album of the artist nothing changes."""
        from .dialogs import SingleOfDialog
        lib = self.lib
        if len({covers._artist(lib, l) for l in labels}) > 1:
            return notify(self, "Mark as single", "Select the singles of one artist at a time.")
        artist = covers._artist(lib, labels[0])
        name = (lib.meta.get(labels[0]).get("creators") or [labels[0].split(" - ", 1)[0]])[0]
        skip = {norm_key(l) for l in labels} | singles.single_keys(self.cat)
        cands = [l for l in lib.items if norm_key(l) not in skip and covers._artist(lib, l) == artist]
        if not cands:
            return notify(self, "Mark as single", f"There is no other album by {name} in your library, so it stays as it is.")
        cands.sort(key=lambda l: (lib.meta.get(l).get("year") or 9999, l.casefold()))
        d = SingleOfDialog(lib, labels, cands, name, self, preset=cands if len(cands) == 1 else ())
        if not d.exec() or not d.chosen:
            return
        with lib.batch():
            for l in labels:
                singles.mark_single(lib, l, d.chosen)
            hidden, kept = singles.hide(lib, labels)
        self.sel.clear()
        self.model.touch_all()
        self.update_bar()
        self.log.emit(f"{hidden} marked as single and hidden as duplicate" + (f", {kept} stay visible (their album is hidden, or they belong to a duplicate set)" if kept else ""))
        self.state.changed.emit()
        self.data_changed.emit()
        self.groups_changed.emit()

    # ------------------------------------------------------------ singles that are on an album you have
    _singles_job = None

    def resolve_singles(self):
        """Find singles that are on an album you already have: the artists are looked up first (Spotify when it is set up, then
        Deezer; what was read is kept, so later runs only look up new ones), then the singles are listed for you to confirm.
        All of it runs in the background (the sidebar's loading line shows it); while it runs this button stops it."""
        if self._singles_job:
            self._singles_job.cancel()
            self.single_btn.setEnabled(False)
            return
        edit = self.mode.value == "singles"
        box = {}

        def work(progress):
            if not edit and singles.pending(self.lib):                  # artists still to look up
                from ..sources import releases
                box["r"] = releases.run(self.lib, self.state.cfg, lambda a, b: None if job.cancelled else progress(a, b),
                                        lambda: job.cancelled, self.log.emit)
                if not job.cancelled:
                    progress(0, 0)                                      # back to the running line: the singles are worked out next
            if not job.cancelled:
                box["items"] = singles.edit_items(self.lib) if edit else singles.proposals(self.lib)

        job = self._singles_job = Job(work)
        self.single_btn.setText("Stop")
        self.single_btn.setToolTip("Stop (what was looked up so far is kept)")
        self.busy.emit(True, "")                                        # the running line
        self.set_status("Preparing singles...")

        def on_progress(a, b):
            self.progress.emit(a, b)
            self.set_status(f"Looking up singles  ·  {100 * a // b}%" if b else "Preparing singles...")

        def done():
            self.busy.emit(False, "")
            self.set_status("")

        def finished():
            self._singles_job = None
            self.single_btn.setEnabled(True)
            self.single_btn.setText("Edit singles" if self.mode.value == "singles" else "Resolve singles")
            self.single_btn.setToolTip("Find singles that are on an album you already have, and hide them")
            r = box.get("r")
            if r:
                self.log.emit(f"Singles: {r['looked']} artists looked up" + (f", {r['failed']} failed" if r["failed"] else ""))
            if box.get("err"):
                done()
                notify(self, "Singles", box["err"])
            elif job.cancelled:
                done()
                self.log.emit("Singles lookup stopped")
            elif box.get("items") is not None and self.isVisible():
                self.singles_dialog(edit=edit, items=box["items"], ready=done)      # the line keeps running until the dialog is there
            else:
                done()

        job.progress.connect(on_progress)
        job.failed.connect(lambda m: box.update(err=m))
        job.finished.connect(finished)
        job.start()

    def singles_dialog(self, edit=False, items=None, ready=None):
        """Open the singles dialog. It is built in small steps so the loading line keeps moving; `ready` is called once it is built."""
        from .dialogs import SinglesDialog
        d = SinglesDialog(self.state, self, edit=edit, items=items, responsive=True)
        if ready:
            ready()
        if d.exec() and d.changed:
            self.log.emit(f"Singles: {d.changed} change(s)")
            self.state.changed.emit()
            self.data_changed.emit()
            self.groups_changed.emit()

    def unmark_single(self, labels):
        """No longer a single: the title is shown again (unless you hid it yourself) and is not offered as a single again."""
        singles.release(self.lib, labels)
        self.sel.clear()
        self.model.touch_all()
        self.update_bar()
        self.state.changed.emit()
        self.data_changed.emit()
        self.groups_changed.emit()

    def set_hidden(self, labels, value):
        """Hidden items disappear from every list (except the Hidden filter) and are left out of collages."""
        for l in labels:
            self.lib.set_hidden(l, value)
            self.sel.discard((self.cat, l))
        self.lib.save()
        self.log.emit(f"{len(labels)} item(s) {'hidden' if value else 'shown again'}")
        self.reload_facets()
        self.refresh()
        self.data_changed.emit()

    def remove_many(self, labels):
        if len(labels) == 1:
            return self.remove(labels[0])
        what = "images" if self.images else "items"
        gone = "from Patchwork. Your original files are not touched." if self.images else "and their posters."
        if not confirm(self, f"Remove {what}", f"Remove {len(labels)} {what}?\nThis deletes them {gone} Hide them instead to keep them out of sight.", "Remove", danger=True):
            return
        with self.lib.batch():
            for l in labels:
                self.lib.forget(l)
                self.state.groups.remove_member(self.cat, l)
            self.lib.save()
        self.sel.clear()
        self.data_changed.emit()
        self.groups_changed.emit()

    def merge_duplicates(self):
        from .dialogs import DuplicatesDialog
        edit = self.mode.value == "dups"
        only = {l for _, l in self.visible()} if edit else None          # editing: just the duplicates the filters show
        d = DuplicatesDialog(self.state, self.cat, self, edit=edit, only=only)      # (a group page has no kind of its own, only a category)
        if d.exec() and d.changed:
            self.log.emit(f"Duplicates resolved: {d.changed} change(s)")
            self.state.changed.emit()
            self.data_changed.emit()
            self.groups_changed.emit()

    def replace_poster(self, label_):
        path, _ = QFileDialog.getOpenFileName(self, "Choose image" if self.images else "Choose poster", "", "Images (*.jpg *.jpeg *.png *.webp)")
        if path:
            if self.lib.poster(label_):
                self.state.thumbs.invalidate(self.lib.poster(label_))
            self.state.thumbs.invalidate(self.lib.set_poster(label_, Path(path)))
            self.refresh()

    def rename(self, label_):
        """Give an item the name you want it to have. Only the shown name changes: the item keeps its label, poster,
        groups and hidden / duplicate state, and syncs keep matching it by its source name."""
        shown = display_title(self.lib, label_)
        new = ask_text(self, "Rename", "New name:", shown, "Rename")
        if new and new.strip() and new.strip() != shown:
            self.lib.meta.set_name(label_, new.strip())
            self.lib.save()
            self.state.changed.emit()
            self.data_changed.emit()

    def edit_metadata(self, label_):
        from .dialogs import MetadataDialog
        d = MetadataDialog(self.state, self.cat, label_, self)
        if d.exec() and d.changed:
            self.state.changed.emit()
            self.reload_facets()
            self.data_changed.emit()

    def remove(self, label_):
        gone = "from Patchwork. Your original file is not touched." if self.images else "and its poster."
        if confirm(self, "Remove", f"Remove '{display_title(self.lib, label_)}'?\nThis deletes it {gone} Hide it instead to keep it out of sight.", "Remove", danger=True):
            self.lib.forget(label_)
            self.lib.save()
            in_groups = bool(self.state.groups.groups_of(self.cat, label_))
            self.state.groups.remove_member(self.cat, label_)
            self.sel.discard((self.cat, label_))
            self.data_changed.emit()
            if in_groups:
                self.groups_changed.emit()

    # ------------------------------------------------------------ your own images (kind "images")
    def add_images_dialog(self):
        paths, _ = QFileDialog.getOpenFileNames(self, "Add images", "", "Images (*.jpg *.jpeg *.png *.webp)")
        if paths:
            self.add_images(paths)

    def add_images(self, paths):
        """Copy image files (or every image inside the folders given) into the library; on a group page they join the group."""
        files = []
        for p in map(Path, paths):
            if p.is_dir():
                files += sorted(f for f in p.rglob("*") if f.suffix.lower() in IMG_EXT)
            elif p.suffix.lower() in IMG_EXT:
                files.append(p)
        added, skipped = [], 0
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            from PIL import Image
            for f in files:
                try:
                    with Image.open(f) as im:
                        im.verify()                                   # a broken file would only show as an empty card
                except Exception:
                    skipped += 1
                    continue
                label = self.lib.add_file(f)
                self.state.thumbs.invalidate(self.lib.poster(label))
                added.append(label)
        finally:
            QApplication.restoreOverrideCursor()
        if added:
            self.lib.save()
            for name in self.names:
                self.state.add_group(self.cat, name, added)
            self.log.emit(f"Added {len(added)} image(s)")
            self.data_changed.emit()
            if self.group:
                self.groups_changed.emit()
        if skipped or not files:
            notify(self, "Add images", f"{skipped} file(s) could not be read as images." if skipped else "No image files found (jpg, png or webp).")

    def dragEnterEvent(self, e):
        if self.images and e.mimeData().hasUrls():
            e.acceptProposedAction()

    def dropEvent(self, e):
        if self.images and e.mimeData().hasUrls():
            e.acceptProposedAction()
            self.add_images([u.toLocalFile() for u in e.mimeData().urls() if u.isLocalFile()])

    def add_item(self):
        title = ask_text(self, f"Add to {self.lib.title}", f"Title to add to {self.lib.title} (a poster is fetched on the next sync):", "", "Add")
        if not title:
            return
        self.lib.unforget(title)                     # adding by hand overrides an earlier removal
        if not self.lib.add(title):
            notify(self, "Add", "That item is already in the list.")
            return
        path, _ = QFileDialog.getOpenFileName(self, "Choose a poster (optional)", "", "Images (*.jpg *.jpeg *.png *.webp)")
        if path:
            self.lib.set_poster(title, Path(path))
        self.lib.save()
        self.data_changed.emit()
