"""
Module panel helpers shared by the Epona modules: the extension banner and a panel that never gets wider than
Slicer's module panel.

Slicer's module panel is a scroll area without a horizontal scroll bar, so content whose minimum width is larger than
the panel was cut off on the right and kept the panel from getting narrower: a combo box asked for the width of its
longest item, a button for its whole text and a form row for label + field side by side. fitPanel() lets them narrow
(same method as Tarvos / Taranis): combo boxes size themselves from a few characters and cut a long item with "...",
labels wrap, form rows put the field under a long label. ElidedButton is a push button that may get narrower than its
text and then shows it cut with "..." (the full text in the tooltip).
"""

import logging
import os

import qt

BANNER_OBJECT_NAME = "EponaBanner"
BANNER_HEIGHT = 120           # px until the banner knows its width

COMBO_MIN_CHARACTERS = 8      # a combo box shows at least this many characters, but never asks for more
COMBO_MIN_WIDTH = 60          # px
COMBO_POPUP_MAX_WIDTH = 600   # px: the open list is as wide as its longest item, up to this
LABEL_MIN_WIDTH = 120         # px: a label holding one long word (a node name) may narrow to this and cut the word
BUTTON_MIN_WIDTH = 40         # px: an ElidedButton may get this narrow
BUTTON_TEXT_MARGIN = 14       # px: frame and padding of a push button around its text

_CAPPED_LABEL = "eponaFitCappedWidth"
_BASE_MINIMUM = "eponaFitBaseMinimumHeight"
_GUARDS = []


def bannerPath():
    """The Epona banner: Resources/Images next to the EponaLib folder (source tree: Easy_fusion/Resources,
    installed extension: the Resources folder of the scripted modules)."""
    return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "Resources", "Images",
                        "banner.jpg")


class BannerLabel(qt.QLabel):
    """The extension banner, as wide as the module panel (aspect ratio kept, sharp on scaled displays)."""

    def __init__(self, path):
        qt.QLabel.__init__(self)
        self.setObjectName(BANNER_OBJECT_NAME)
        self._pixmap = qt.QPixmap(path)
        self._shownWidth = -1
        self.setAlignment(qt.Qt.AlignCenter)
        self.setSizePolicy(qt.QSizePolicy.Ignored, qt.QSizePolicy.Fixed)
        self.setMinimumWidth(1)
        self.setFixedHeight(BANNER_HEIGHT)

    def resizeEvent(self, event):
        qt.QLabel.resizeEvent(self, event)
        width = self.contentsRect().width()
        if width < 20 or width == self._shownWidth or self._pixmap.isNull():
            return
        self._shownWidth = width
        try:
            ratio = float(self.devicePixelRatioF())
        except Exception:
            ratio = 1.0
        scaled = self._pixmap.scaledToWidth(int(round(width * ratio)), qt.Qt.SmoothTransformation)
        try:
            scaled.setDevicePixelRatio(ratio)
        except Exception:
            pass
        self.setFixedHeight(int(round(scaled.height() / ratio)))
        self.setPixmap(scaled)


def addBanner(layout, moduleName=""):
    """The Epona banner at the top of a module panel; None (and a warning) when the file is missing."""
    path = bannerPath()
    if not os.path.exists(path):
        logging.warning(f"{moduleName or 'Epona'}: banner file not found at {path}")
        return None
    banner = BannerLabel(path)
    layout.addWidget(banner)
    return banner


class ElidedButton(qt.QPushButton):
    """A push button that may get narrower than its text (down to BUTTON_MIN_WIDTH): the text is then cut with "..."
    and the full text is added to the tooltip. Use setFullText() to change the text."""

    def __init__(self, text, minimumWidth=BUTTON_MIN_WIDTH):
        qt.QPushButton.__init__(self, text)
        self._fullText = text
        self._baseToolTip = ""     # tooltip given by the module
        self._lastToolTip = None   # tooltip this class set last
        self.setMinimumWidth(minimumWidth)
        self.setSizePolicy(qt.QSizePolicy.Expanding, qt.QSizePolicy.Fixed)

    def fullText(self):
        return self._fullText

    def setFullText(self, text):
        self._fullText = text
        self._elide()

    def resizeEvent(self, event):
        qt.QPushButton.resizeEvent(self, event)
        self._elide()

    def _textWidth(self, metrics, text):
        try:
            return metrics.horizontalAdvance(text)
        except Exception:
            return metrics.width(text)

    def _elide(self):
        try:
            available = int(self.width) - BUTTON_TEXT_MARGIN
            shown = self._fullText
            metrics = self.fontMetrics()
            if available > 0 and self._textWidth(metrics, shown) > available:
                shown = metrics.elidedText(shown, qt.Qt.ElideRight, available)
            if self.text != shown:
                self.setText(shown)
            current = self.toolTip
            if current != self._lastToolTip:
                self._baseToolTip = current   # set by the module meanwhile
            wanted = self._baseToolTip
            if shown != self._fullText:
                wanted = f"{self._fullText}\n{wanted}" if wanted else self._fullText
            if current != wanted:
                self.toolTip = wanted
            self._lastToolTip = wanted
        except Exception:
            pass   # deleted while a resize was pending


# --- panels that never get wider than the module panel -----------------------------------------------------------

def _narrowCombo(combo, root):
    if combo.sizeAdjustPolicy != qt.QComboBox.AdjustToMinimumContentsLengthWithIcon:
        combo.setSizeAdjustPolicy(qt.QComboBox.AdjustToMinimumContentsLengthWithIcon)
    if combo.minimumContentsLength <= 0 or combo.minimumContentsLength > COMBO_MIN_CHARACTERS * 2:
        combo.setMinimumContentsLength(COMBO_MIN_CHARACTERS)
    policy = combo.sizePolicy
    if policy.horizontalPolicy() == qt.QSizePolicy.Preferred:
        policy.setHorizontalPolicy(qt.QSizePolicy.Expanding)
        combo.setSizePolicy(policy)
    # Qt caches the minimum size hint from the longest item and a ctkComboBox keeps asking for its current item's
    # full width: an explicit minimum width replaces both
    if combo.minimumWidth == 0:
        combo.setMinimumWidth(COMBO_MIN_WIDTH)
    if combo.inherits("ctkComboBox") and combo.elideMode == qt.Qt.ElideNone:
        combo.elideMode = qt.Qt.ElideMiddle
    view = combo.view()
    if view is not None and combo.count > 0:
        wanted = min(COMBO_POPUP_MAX_WIDTH, int(view.sizeHintForColumn(0)) + 30)
        if view.minimumWidth != wanted:
            view.setMinimumWidth(wanted)   # the open list shows the full names
    # containers that may not shrink below their preferred width (collapsible sections) would pass a wide combo on
    parent = combo.parentWidget()
    while parent is not None:
        policy = parent.sizePolicy
        if policy.horizontalPolicy() == qt.QSizePolicy.Minimum:
            policy.setHorizontalPolicy(qt.QSizePolicy.Preferred)
            parent.setSizePolicy(policy)
        if parent == root:
            break
        parent = parent.parentWidget()


def _isTextLabel(label):
    if label.objectName == BANNER_OBJECT_NAME:
        return False
    try:
        pixmap = label.pixmap
        if pixmap is not None and not pixmap.isNull():
            return False
    except Exception:
        pass
    return True


def _baseMinimumHeight(widget):
    value = widget.property(_BASE_MINIMUM)
    if value is None:
        value = int(widget.minimumHeight)
        widget.setProperty(_BASE_MINIMUM, value)
    return int(value)


def _wrapLabel(label):
    if not _isTextLabel(label):
        return
    if label.sizePolicy.horizontalPolicy() == qt.QSizePolicy.Ignored:
        return   # already takes any width
    if not label.wordWrap:
        label.wordWrap = True
    # a wrapped label is still as wide as its longest word: a long node name without spaces may be cut instead
    capped = bool(label.property(_CAPPED_LABEL))
    longest = label.minimumSizeHint.width()
    if longest > LABEL_MIN_WIDTH and (capped or label.minimumWidth == 0):
        if label.minimumWidth != LABEL_MIN_WIDTH:
            label.setMinimumWidth(LABEL_MIN_WIDTH)
        label.setProperty(_CAPPED_LABEL, True)
    elif capped:
        label.setMinimumWidth(0)
        label.setProperty(_CAPPED_LABEL, False)
    # its height at the current width as minimum, so a short panel does not squeeze the lines together
    if not label.isVisible() or label.width < 30:
        return
    if label.maximumHeight == label.minimumHeight and label.property(_BASE_MINIMUM) is None:
        return   # fixed height set by the module
    height = label.heightForWidth(label.width)
    if height <= 0:
        height = label.sizeHint.height()
    wanted = max(_baseMinimumHeight(label), int(height))
    if label.minimumHeight != wanted:
        label.setMinimumHeight(wanted)


def _fitOnce(root):
    for combo in root.findChildren("QComboBox"):
        try:
            _narrowCombo(combo, root)
        except Exception:
            pass
    for label in root.findChildren("QLabel"):
        try:
            _wrapLabel(label)
        except Exception:
            pass
    for form in root.findChildren("QFormLayout"):
        try:
            if form.rowWrapPolicy == qt.QFormLayout.DontWrapRows:
                form.setRowWrapPolicy(qt.QFormLayout.WrapLongRows)
        except Exception:
            pass


class _PanelGuard(qt.QObject):
    """Fits the panel again shortly after it is resized or shown (fast) or re-laid out: rows added, a section
    expanded, a text changed (slow, so labels updated while reading cost little)."""

    FAST_MS = 60
    SLOW_MS = 400

    def __init__(self, root):
        qt.QObject.__init__(self)
        self.root = root
        self.timer = qt.QTimer()
        self.timer.setSingleShot(True)
        self.timer.connect("timeout()", self.apply)

    def eventFilter(self, obj, event):
        try:
            kind = event.type()
            if kind in (qt.QEvent.Resize, qt.QEvent.Show):
                if not self.timer.isActive() or self.timer.interval > self.FAST_MS:
                    self.timer.setInterval(self.FAST_MS)
                    self.timer.start()
            elif kind == qt.QEvent.LayoutRequest and not self.timer.isActive():
                self.timer.setInterval(self.SLOW_MS)
                self.timer.start()
        except Exception:
            pass
        return False

    def apply(self):
        try:
            if self.root.isVisible():
                _fitOnce(self.root)
        except Exception:
            pass   # the panel was deleted (module reloaded)


def fitPanel(root):
    """Never wider than the module panel: combo boxes below root elide long items with "...", labels wrap, long form
    rows wrap (see above). Re-applied automatically while the panel is used (new rows, changed texts). Safe to call
    repeatedly."""
    if root is None:
        return
    guard = None
    for existing in list(_GUARDS):
        try:
            if existing.root == root:
                guard = existing
                break
        except Exception:
            _GUARDS.remove(existing)   # its panel was deleted
    if guard is None:
        guard = _PanelGuard(root)
        root.installEventFilter(guard)
        _GUARDS.append(guard)
    _fitOnce(root)


def releasePanel(root):
    """Remove the guard of root (module cleanup)."""
    for existing in list(_GUARDS):
        try:
            if existing.root == root:
                existing.timer.stop()
                root.removeEventFilter(existing)
                _GUARDS.remove(existing)
        except Exception:
            _GUARDS.remove(existing)
