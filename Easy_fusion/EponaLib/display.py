"""Display helpers: window / level kept in sync between volumes, slice views kept at the same position, Hot Iron
color stops, Epona's own color tables (Resources/ColorMaps), color table lookup, color legends of the fusion views."""

import csv
import logging
import os
import re

import qt
import slicer
import vtk

from .layouts import COMPARE_PET_ONLY_ATTRIBUTE, fieldOfViewForTarget, PET_ONLY_SOURCE_ROLE, PET_ONLY_VOLUME_ATTRIBUTE


# PET window/level is kept identical between the fusion PET and its PET-only (inverted grey) twin.
_windowLevelSync = {"nodes": None, "tags": [], "busy": False}


def bindWindowLevelSync(displayNodeA, displayNodeB):
    state = _windowLevelSync
    if state["nodes"] is not None and state["nodes"][0] is displayNodeA and state["nodes"][1] is displayNodeB:
        return
    unbindWindowLevelSync()
    state["nodes"] = (displayNodeA, displayNodeB)
    state["tags"] = [
        (displayNodeA, displayNodeA.AddObserver(
            vtk.vtkCommand.ModifiedEvent, lambda caller, event: _syncWindowLevel(displayNodeA, displayNodeB))),
        (displayNodeB, displayNodeB.AddObserver(
            vtk.vtkCommand.ModifiedEvent, lambda caller, event: _syncWindowLevel(displayNodeB, displayNodeA))),
    ]


def unbindWindowLevelSync():
    state = _windowLevelSync
    for node, tag in state["tags"]:
        try:
            node.RemoveObserver(tag)
        except Exception:
            pass
    state["tags"] = []
    state["nodes"] = None


def releaseOrphanPetOnlyTwins():
    """
    Remove PET-only twins (Epona's and Compare's) whose source PET is no longer in the scene. A twin shares the
    PET's voxel array, so without this a PET deleted in the Data module (or by Castor) stayed in memory until the
    scene was closed. Returns the number of twins removed.
    """
    scene = slicer.mrmlScene
    removed = 0
    for node in list(slicer.util.getNodesByClass("vtkMRMLScalarVolumeNode")):
        if not (node.GetAttribute(PET_ONLY_VOLUME_ATTRIBUTE) or node.GetAttribute(COMPARE_PET_ONLY_ATTRIBUTE)):
            continue
        sourceID = node.GetNodeReferenceID(PET_ONLY_SOURCE_ROLE)
        if sourceID and scene.GetNodeByID(sourceID) is not None:
            continue
        displayNode = node.GetDisplayNode()
        state = _windowLevelSync
        if displayNode is not None and state["nodes"] is not None and any(n is displayNode for n in state["nodes"]):
            unbindWindowLevelSync()
        scene.RemoveNode(node)
        if displayNode is not None and displayNode.GetScene() is not None:
            scene.RemoveNode(displayNode)
        removed += 1
    return removed


def _syncWindowLevel(source, target):
    state = _windowLevelSync
    if state["busy"]:
        return
    if (abs(source.GetWindow() - target.GetWindow()) < 1e-9
            and abs(source.GetLevel() - target.GetLevel()) < 1e-9):
        return
    state["busy"] = True
    try:
        wasModifying = target.StartModify()
        target.SetAutoWindowLevel(False)
        target.SetWindow(source.GetWindow())
        target.SetLevel(source.GetLevel())
        target.EndModify(wasModifying)
    finally:
        state["busy"] = False


class WindowLevelLink:
    """
    Keeps window / level identical between two scalar display nodes, in both directions. Unlike the functions
    above (one pair for Epona), any number of links can exist, e.g. PET <-> its PET-only twin for each time point
    and time point 1 <-> time point 2. Links may form a chain: every link has its own guard, and equal values
    are never written again, so a change travels along the chain once and stops.
    """

    def __init__(self):
        self.nodes = None
        self._tags = []
        self._busy = False

    def bind(self, displayNodeA, displayNodeB):
        if self.nodes is not None and self.nodes[0] is displayNodeA and self.nodes[1] is displayNodeB:
            return
        self.unbind()
        if displayNodeA is None or displayNodeB is None or displayNodeA is displayNodeB:
            return
        self.nodes = (displayNodeA, displayNodeB)
        self._tags = [
            (displayNodeA, displayNodeA.AddObserver(
                vtk.vtkCommand.ModifiedEvent, lambda caller, event: self._sync(displayNodeA, displayNodeB))),
            (displayNodeB, displayNodeB.AddObserver(
                vtk.vtkCommand.ModifiedEvent, lambda caller, event: self._sync(displayNodeB, displayNodeA))),
        ]

    def unbind(self):
        for node, tag in self._tags:
            try:
                node.RemoveObserver(tag)
            except Exception:
                pass
        self._tags = []
        self.nodes = None

    def syncFrom(self, source):
        """Copy the window of source (one of the two linked nodes) to the other one now."""
        if self.nodes is not None and source in self.nodes:
            self._sync(source, self.nodes[1] if source is self.nodes[0] else self.nodes[0])

    def _sync(self, source, target):
        if self._busy:
            return
        if (abs(source.GetWindow() - target.GetWindow()) < 1e-9
                and abs(source.GetLevel() - target.GetLevel()) < 1e-9):
            return
        self._busy = True
        try:
            wasModifying = target.StartModify()
            target.SetAutoWindowLevel(False)
            target.SetWindow(source.GetWindow())
            target.SetLevel(source.GetLevel())
            target.EndModify(wasModifying)
        finally:
            self._busy = False


def copySliceGeometry(source, target):
    """Same slice plane, position, pan and zoom (anatomical width), keeping the target's aspect ratio."""
    wasModifying = target.StartModify()
    target.GetSliceToRAS().DeepCopy(source.GetSliceToRAS())
    target.SetXYZOrigin(*source.GetXYZOrigin())
    fieldOfView = fieldOfViewForTarget(source.GetFieldOfView(), target.GetDimensions())
    if fieldOfView is not None:
        target.SetFieldOfView(*fieldOfView)
    target.UpdateMatrices()
    target.EndModify(wasModifying)


def sliceOrientation(sliceNode):
    """ "Axial", "Sagittal", "Coronal", "Reformat"... (None if the slice node cannot tell)."""
    for getterName in ("GetOrientation", "GetOrientationString"):   # the second: Slicer before 4.11
        getter = getattr(sliceNode, getterName, None)
        if getter is not None:
            try:
                return getter()
            except Exception:
                pass
    return None


ASPECT_TOLERANCE = 0.01   # relative difference between the field of view's and the view's height / width


def correctedFieldOfView(fieldOfView, dimensions, tolerance=ASPECT_TOLERANCE):
    """
    The field of view with its height set to match the view's pixel aspect ratio (same width, so the zoom stays),
    or None when it is already right (or the view has no size yet). A field of view whose aspect differs from the
    view's draws the image stretched; Slicer leaves it so when a view was squeezed to zero width or height while a
    layout was being switched (it then scales only one side when the view grows back).
    """
    width, height = float(dimensions[0]), float(dimensions[1])
    fovX, fovY = float(fieldOfView[0]), float(fieldOfView[1])
    if width <= 0 or height <= 0 or fovX <= 0:
        return None
    expectedY = fovX * height / width
    if expectedY > 0 and abs(fovY - expectedY) <= tolerance * expectedY:
        return None
    return (fovX, expectedY, float(fieldOfView[2]))


def repairSliceAspect(sliceNode):
    """Undo a stretched view (see correctedFieldOfView). True if it was changed."""
    corrected = correctedFieldOfView(sliceNode.GetFieldOfView(), sliceNode.GetDimensions())
    if corrected is None:
        return False
    sliceNode.SetFieldOfView(*corrected)
    return True


def viewShapeDiffers(dimensions, viewSize, grid=(1, 1), tolerance=ASPECT_TOLERANCE):
    """
    True when the slice node's size (dimensions) has another shape than the view actually has on screen
    (viewSize: render window pixels; grid: lightbox columns, rows). Shapes only, so it does not depend on the
    screen's pixel ratio. The node then draws for the old shape: the image looks stretched.
    """
    width, height = float(viewSize[0]) / max(1, grid[0]), float(viewSize[1]) / max(1, grid[1])
    if width <= 0 or height <= 0 or dimensions[0] <= 0 or dimensions[1] <= 0:
        return False
    viewAspect = width / height
    nodeAspect = float(dimensions[0]) / float(dimensions[1])
    return abs(nodeAspect - viewAspect) > tolerance * viewAspect


def syncSliceViewSize(sliceWidget):
    """
    Tell a slice node the real size of its view when they disagree, the way Slicer does on a resize event (a
    view resized while hidden, e.g. in a floating window being rebuilt, is not told), then fix the field of
    view's aspect. True if something was changed.
    """
    sliceNode = sliceWidget.mrmlSliceNode() if sliceWidget is not None else None
    if sliceNode is None:
        return False
    try:
        viewSize = sliceWidget.sliceView().renderWindow().GetSize()
        grid = (sliceNode.GetLayoutGridColumns(), sliceNode.GetLayoutGridRows())
    except Exception:
        return False
    changed = False
    if viewShapeDiffers(sliceNode.GetDimensions(), viewSize, grid):
        sliceWidget.sliceLogic().ResizeSliceNode(float(viewSize[0]), float(viewSize[1]))
        changed = True
    return repairSliceAspect(sliceNode) or changed


def _sameGeometry(source, target, tolerance=1e-4):
    if correctedFieldOfView(target.GetFieldOfView(), target.GetDimensions()) is not None:
        return False   # the target is stretched: copy again (that sets its height from its own aspect)
    a, b = source.GetSliceToRAS(), target.GetSliceToRAS()
    if any(abs(a.GetElement(r, c) - b.GetElement(r, c)) > tolerance for r in range(4) for c in range(4)):
        return False
    if any(abs(x - y) > tolerance for x, y in zip(source.GetXYZOrigin(), target.GetXYZOrigin())):
        return False
    return abs(source.GetFieldOfView()[0] - target.GetFieldOfView()[0]) <= tolerance


class SliceGeometrySync:
    """
    Keeps slice position, pan and zoom identical within groups of slice views (e.g. all axial views of both time
    points in Compare; axial fusion, CT and PET views in Epona). Slicer's own view linking is not used: it also
    copies the displayed volumes between views, which must differ here (time point 1 vs 2, fusion vs CT vs PET).
    """

    def __init__(self):
        self.groups = []
        self._observations = []
        self._syncing = False
        # True while the views are being resized (SliceViewResizeWatcher): every view keeps its own geometry until
        # the resize has ended and the views are fitted again. Copying between views that are each resized step by
        # step makes the zoom drift (the views kept zooming out while a window was made smaller).
        self.paused = False

    def setGroups(self, groups):
        """groups: lists of slice nodes that move together. The first node of each group is the reference."""
        paused = self.paused   # a resize in progress stays paused (clear() resets it)
        self.clear()
        self.paused = paused
        self.groups = [list(group) for group in groups if len(group) > 1]
        for group in self.groups:
            for node in group:
                self._observations.append((node, node.AddObserver(vtk.vtkCommand.ModifiedEvent, self._onModified)))

    def clear(self):
        self.paused = False
        for node, tag in self._observations:
            try:
                node.RemoveObserver(tag)
            except Exception:
                pass
        self._observations = []
        self.groups = []

    def alignToReferences(self):
        """Give every view of a group the geometry of the group's first view."""
        for group in self.groups:
            self.syncFrom(group[0], group)

    def _onModified(self, caller, event):
        if self._syncing or self.paused:
            return
        for group in self.groups:
            if any(node is caller for node in group):
                self.syncFrom(caller, group)
                return

    def syncFrom(self, source, group):
        """Copy the source's geometry to the views of its group that currently have the same orientation (a view
        turned to another orientation with its view controller is left alone, not turned back)."""
        orientation = sliceOrientation(source)
        self._syncing = True
        try:
            repairSliceAspect(source)   # a stretched source would pass its stretch on
            for node in group:
                if node is source or sliceOrientation(node) != orientation:
                    continue
                if not _sameGeometry(source, node):
                    copySliceGeometry(source, node)
        finally:
            self._syncing = False


def fitSliceKeepingPosition(sliceLogic, keepSlicePosition=True):
    """FitSliceToAll (centres the view on the volumes and zooms to fit), optionally back on the same slice. The
    slice then goes through the centre of the view's image (the SPECT/PET of a fusion view); a kept slice only when
    it lies outside that image."""
    offset = sliceLogic.GetSliceOffset() if keepSlicePosition else None
    sliceLogic.FitSliceToAll()
    if offset is not None:
        sliceLogic.SetSliceOffset(offset)
    try:
        centerSliceOnVolume(sliceLogic.GetSliceNode(), sliceImageVolume(sliceLogic), onlyIfOutside=keepSlicePosition)
    except Exception:
        logging.debug("Epona: could not centre the slice on the image", exc_info=True)


def sliceImageVolume(sliceLogic):
    """The image a slice view is about: its foreground (the SPECT/PET over the CT/MR of a fusion view), else its
    background volume."""
    for layer in (sliceLogic.GetForegroundLayer(), sliceLogic.GetBackgroundLayer()):
        volume = layer.GetVolumeNode() if layer is not None else None
        if volume is not None and volume.GetImageData() is not None:
            return volume
    return None


def centerSliceOnVolume(sliceNode, volumeNode, onlyIfOutside=False):
    """Move the slice (along its normal, the view is not panned) to the centre of volumeNode. onlyIfOutside: only
    when the slice misses the volume. Returns True when the slice was moved."""
    if sliceNode is None or volumeNode is None:
        return False
    bounds = [0.0] * 6
    volumeNode.GetRASBounds(bounds)
    if bounds[1] < bounds[0]:
        return False
    sliceToRAS = sliceNode.GetSliceToRAS()
    if onlyIfOutside:
        normal = [sliceToRAS.GetElement(i, 2) for i in range(3)]
        offset = sum(sliceToRAS.GetElement(i, 3) * normal[i] for i in range(3))
        along = [x * normal[0] + y * normal[1] + z * normal[2]
                 for x in bounds[0:2] for y in bounds[2:4] for z in bounds[4:6]]
        if min(along) - 0.5 <= offset <= max(along) + 0.5:
            return False
    sliceNode.JumpSliceByOffsetting((bounds[0] + bounds[1]) / 2.0, (bounds[2] + bounds[3]) / 2.0,
                                    (bounds[4] + bounds[5]) / 2.0)
    return True


def keepMipZoom(threeDView, viewNode):
    """
    Slicer sets an orthographic camera's zoom (parallel scale) to the view node's field of view every time the view
    node changes, e.g. when the MIP rotation is started or stopped: the MIP jumped to another zoom. Copy the zoom on
    screen into the view node first (call it inside the same StartModify / EndModify), so such a change keeps it.
    """
    if threeDView is None or viewNode is None:
        return
    try:
        renderer = threeDView.renderWindow().GetRenderers().GetFirstRenderer()
        camera = renderer.GetActiveCamera() if renderer is not None else None
        if camera is None or not camera.GetParallelProjection():
            return
        scale = float(camera.GetParallelScale())
        if scale > 0 and abs(float(viewNode.GetFieldOfView()) - scale) > 1e-6:
            viewNode.SetFieldOfView(scale)
    except Exception:
        logging.debug("Epona: could not keep the MIP zoom", exc_info=True)


def useSmallestOrientationMarker(viewNode):
    """The orientation marker (the cube / figure with A, S, R... set in Slicer's view settings) at its smallest
    size in this view. The marker type itself is left as the user chose it."""
    if viewNode is None or not hasattr(viewNode, "SetOrientationMarkerSize"):
        return
    try:
        small = slicer.vtkMRMLAbstractViewNode.OrientationMarkerSizeSmall
        if viewNode.GetOrientationMarkerSize() != small:
            viewNode.SetOrientationMarkerSize(small)
    except Exception:
        logging.debug("Epona: could not make the orientation marker small", exc_info=True)


# Views are fitted again this long after their size stopped changing (dragging a window edge resizes them many times)
VIEW_RESIZE_FIT_DELAY_MS = 500


class SliceViewResizeWatcher:
    """
    Notices size changes of slice views (window resized, module panel shown or hidden, Monitor 2 window placed)
    from their slice nodes' dimensions, and calls onResized once no view has changed size for delayMs.
    onResizeStarted (optional) is called at the first change of a resize.
    """

    def __init__(self, onResized, onResizeStarted=None, delayMs=VIEW_RESIZE_FIT_DELAY_MS):
        self._onResized = onResized
        self._onResizeStarted = onResizeStarted
        self._observations = []
        self._sizes = {}
        self._timer = qt.QTimer()
        self._timer.setSingleShot(True)
        self._timer.setInterval(int(delayMs))
        self._timer.connect("timeout()", self._fire)

    def watch(self, sliceNodes):
        """Follow these slice nodes (the views of the current layout). Unchanged list: nothing to do."""
        nodes = [node for node in sliceNodes if node is not None]
        if [node for node, _ in self._observations] == nodes:
            return
        self._removeObservers()
        for node in nodes:
            self._sizes[node.GetID()] = self._size(node)
            self._observations.append((node, node.AddObserver(vtk.vtkCommand.ModifiedEvent, self._onModified)))

    def stop(self):
        self._timer.stop()
        self._removeObservers()

    @staticmethod
    def _size(node):
        dimensions = node.GetDimensions()
        return (int(dimensions[0]), int(dimensions[1]))

    def _removeObservers(self):
        for node, tag in self._observations:
            try:
                node.RemoveObserver(tag)
            except Exception:
                pass
        self._observations = []
        self._sizes = {}

    def _onModified(self, caller, event):
        size = self._size(caller)
        key = caller.GetID()
        if self._sizes.get(key) == size:
            return   # scrolling, panning, zooming...: not a resize
        self._sizes[key] = size
        if size[0] <= 0 or size[1] <= 0:
            return   # a view squeezed to nothing while a layout is rebuilt: wait for its real size
        if not self._timer.isActive() and self._onResizeStarted is not None:
            try:
                self._onResizeStarted()
            except Exception:
                logging.exception("Epona: view resize start handler failed")
        self._timer.start()   # (re)started: fires once the views have kept their size for the delay

    def _fire(self):
        try:
            self._onResized()
        except Exception:
            logging.exception("Epona: fitting the views after a resize failed")


def fillHotIronTable(colorNode):
    """Write Epona's 256-color Hot Iron table into a color table node (idempotent: also repairs a broken one)."""
    wasModifying = colorNode.StartModify()
    try:
        colorNode.SetTypeToUser()
        colorNode.SetNumberOfColors(256)
        # SetColor(index, name, ...) names each color. Only Slicer versions without SetColorDefined (before 5.4)
        # also need SetNamesInitialised; newer ones print a deprecation warning for it.
        if not hasattr(colorNode, "SetColorDefined") and hasattr(colorNode, "SetNamesInitialised"):
            colorNode.SetNamesInitialised(True)
        for i in range(256):
            r, g, b = hotIronRGB(i / 255.0)
            colorNode.SetColor(i, f"Color{i}", r, g, b, 1.0)
        colorNode.GetLookupTable().SetTableRange(0, 255)
    finally:
        colorNode.EndModify(wasModifying)


def hotIronRGB(t):
    """Custom Hot Iron color stops for t in [0, 1]."""
    if t <= 0.5:
        r, g, b = t * 2, 0.0, 0.0
    elif t <= 0.75:
        r, g, b = 1.0, (t - 0.5) * 4, 0.0
    else:
        r, g, b = 1.0, 1.0, (t - 0.75) * 4
    return (min(max(r, 0.0), 1.0), min(max(g, 0.0), 1.0), min(max(b, 0.0), 1.0))


# Epona's own color maps: 256 "r,g,b" rows (0..1) in Resources/ColorMaps/<name>.csv next to the EponaLib folder
# (source tree: Easy_fusion/Resources, installed extension: the Resources folder of the scripted modules)
CUSTOM_COLOR_MAP_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "Resources",
                                    "ColorMaps")
CUSTOM_COLOR_MAPS = ("Hel", "Vanaheim", "Jotun", "TruGold", "Valhalla")
# Color maps left off the module toolbars to keep them narrow (still in the panels)
TOOLBAR_HIDDEN_COLOR_MAPS = ("Red", "Vanaheim", "Jotun", "Valhalla")
_customColorCache = {}


def customColorTable(name):
    """The (r, g, b) rows of one of Epona's own color maps (read once), or None if its file is missing or broken."""
    if name not in _customColorCache:
        rows = None
        try:
            with open(os.path.join(CUSTOM_COLOR_MAP_DIR, name + ".csv"), newline="") as file:
                rows = [tuple(min(max(float(value), 0.0), 1.0) for value in row[:3])
                        for row in csv.reader(file) if len(row) >= 3]
        except (OSError, ValueError):
            rows = None
        _customColorCache[name] = rows or None
    return _customColorCache[name]


def customColorRGB(name):
    """rgbAt(t) for t in [0, 1] of one of Epona's own color maps (for the toolbar swatch), or None."""
    rows = customColorTable(name)
    if not rows:
        return None

    def rgbAt(t):
        return rows[int(round(min(max(t, 0.0), 1.0) * (len(rows) - 1)))]
    return rgbAt


def fillColorTable(colorNode, rows):
    """Write (r, g, b) rows into a color table node (idempotent: also repairs a table that came back broken)."""
    wasModifying = colorNode.StartModify()
    try:
        colorNode.SetTypeToUser()
        colorNode.SetNumberOfColors(len(rows))
        # Only Slicer versions without SetColorDefined (before 5.4) need SetNamesInitialised (see fillHotIronTable)
        if not hasattr(colorNode, "SetColorDefined") and hasattr(colorNode, "SetNamesInitialised"):
            colorNode.SetNamesInitialised(True)
        for i, (r, g, b) in enumerate(rows):
            colorNode.SetColor(i, f"Color{i}", r, g, b, 1.0)
        colorNode.GetLookupTable().SetTableRange(0, len(rows) - 1)
    finally:
        colorNode.EndModify(wasModifying)


def customColorNode(name):
    """The color table node of one of Epona's own color maps, created (and refilled) from its file; None if missing."""
    rows = customColorTable(name)
    if not rows:
        return None
    colorNode = next((node for node in slicer.util.getNodesByClass("vtkMRMLColorTableNode")
                      if node.GetName() == name), None)
    if colorNode is None:
        colorNode = slicer.vtkMRMLColorTableNode()
        colorNode.SetName(name)
        fillColorTable(colorNode, rows)
        slicer.mrmlScene.AddNode(colorNode)
    else:
        fillColorTable(colorNode, rows)
    return colorNode


def repairCustomColorNodes():
    """After a scene load: refill Epona's own color tables (also copies renamed on import, e.g. "Hel_1")."""
    for node in slicer.util.getNodesByClass("vtkMRMLColorTableNode"):
        match = re.match(r"^(.+?)([_ ]\d+)?$", node.GetName() or "")
        rows = customColorTable(match.group(1)) if match and match.group(1) in CUSTOM_COLOR_MAPS else None
        if rows:
            fillColorTable(node, rows)


def findColorNode(name):
    """
    The color table (or other color node) with this name, e.g. "Red", "Inferno", "PET-Rainbow2"; None if there is
    none. Only color nodes are searched: other nodes share names with color tables (the Red slice view is "Red").
    """
    for node in slicer.util.getNodesByClass("vtkMRMLColorNode"):
        if node.GetName() == name:
            return node
    return None


# Color legends: Slicer's color legend display node of the PET, shown only in the fusion views. It draws the PET's
# color map over its window range, and follows both by itself (color map buttons, presets, window / level drags).
COLOR_LEGEND_OWNER_ATTRIBUTE = "Epona.ColorLegendOwner"   # "Epona", "Compare1", "Compare2": one legend per owner
SETTINGS_SHOW_COLOR_LEGEND = "Epona/ShowColorLegend"       # shared by both modules (default on)


def colorLegendsEnabled():
    return str(qt.QSettings().value(SETTINGS_SHOW_COLOR_LEGEND, "true")).lower() in ("true", "1")


def setColorLegendsEnabled(enabled):
    qt.QSettings().setValue(SETTINGS_SHOW_COLOR_LEGEND, "true" if enabled else "false")


def sliceNodeIDs(viewNames):
    """IDs of the slice nodes of these views; views not created yet get the ID Slicer will give them."""
    ids = []
    for name in viewNames:
        node = slicer.mrmlScene.GetSingletonNode(name, "vtkMRMLSliceNode")
        ids.append(node.GetID() if node is not None else f"vtkMRMLSliceNode{name}")
    return ids


def colorLegendNumberFormat(upper):
    """Legend label format: one decimal for SUV-like ranges, whole numbers for Bq/mL or counts."""
    return "%.1f" if upper is None or abs(upper) < 100 else "%.0f"


def showColorLegend(owner, volumeNode, viewNodeIDs, title=""):
    """
    The owner's color legend of volumeNode, in viewNodeIDs only. A legend of this owner on another volume is removed,
    and so is this one when volumeNode is None or legends are turned off. Returns the legend node or None.
    """
    if not hasattr(slicer, "vtkMRMLColorLegendDisplayNode"):  # Slicer before 5.0
        return None
    displayNode = volumeNode.GetDisplayNode() if volumeNode is not None else None
    wanted = displayNode is not None and bool(viewNodeIDs) and colorLegendsEnabled()
    legend = None
    for node in slicer.util.getNodesByClass("vtkMRMLColorLegendDisplayNode"):
        if node.GetAttribute(COLOR_LEGEND_OWNER_ATTRIBUTE) != owner:
            continue
        primary = node.GetPrimaryDisplayNode()
        if wanted and legend is None and primary is not None and primary.GetID() == displayNode.GetID():
            legend = node
        else:
            slicer.mrmlScene.RemoveNode(node)
    if not wanted:
        return None
    if legend is None:
        legend = slicer.mrmlScene.AddNewNodeByClass("vtkMRMLColorLegendDisplayNode",
                                                    f"{volumeNode.GetName()} color legend")
        legend.SetAttribute(COLOR_LEGEND_OWNER_ATTRIBUTE, owner)
        volumeNode.AddAndObserveDisplayNodeID(legend.GetID())
        legend.SetAndObservePrimaryDisplayNode(displayNode)
    wasModifying = legend.StartModify()
    try:
        upper = displayNode.GetWindowLevelMax() if hasattr(displayNode, "GetWindowLevelMax") else None
        # Looks only: a setter missing from this Slicer version is skipped
        for setterName, args in (("SetOrientation", (1,)),            # vertical
                                 ("SetUseColorNamesForLabels", (False,)),  # Epona's tables name colors "Color0", ...
                                 ("SetSize", (0.08, 0.4)),
                                 ("SetLabelFormat", (colorLegendNumberFormat(upper),)),
                                 ("SetTitleText", (title or "",))):
            setter = getattr(legend, setterName, None)
            if setter is not None:
                setter(*args)
        legend.RemoveAllViewNodeIDs()
        for viewNodeID in viewNodeIDs:
            legend.AddViewNodeID(viewNodeID)
        legend.SetVisibility(True)
    finally:
        legend.EndModify(wasModifying)
    return legend


# ---------------------------------------------------------------------------
# MIP transfer functions (Epona's MIP and the compare MIPs)
# ---------------------------------------------------------------------------

MIP_END_POINT_MIN_GAP = 0.05   # extra end points only when this fraction of the window away (small GPU tables)


def mipColorPoints(lower, upper, dataRange=None, minGap=MIP_END_POINT_MIN_GAP):
    """
    (value, grey) points of the MIP color function: white (1) at `lower` to black (0) at `upper`. White is
    carried down to the data minimum and black up to the data maximum, so every voxel value lies inside the
    function: the hottest voxels stay black whatever range the GPU builds its color table over (values outside
    the function's own range were drawn white after the first Go until a window preset rebuilt the MIP).
    An end point closer than minGap x window is left out (clamping covers it, and the GPU table stays small).
    """
    lower, upper = float(lower), float(upper)
    if not upper > lower:
        upper = lower + max(abs(lower) * 1e-6, 1e-6)
    points = [(lower, 1.0), (upper, 0.0)]
    if dataRange is not None:
        gap = (upper - lower) * minGap
        dataMinimum, dataMaximum = float(dataRange[0]), float(dataRange[1])
        if dataMinimum < lower - gap:
            points.insert(0, (dataMinimum, 1.0))
        if dataMaximum > upper + gap:
            points.append((dataMaximum, 0.0))
    return points


def _setClamping(function):
    setter = getattr(function, "SetClamping", None)
    if setter is not None:
        setter(1)


def setMipTransferFunctions(vrDisplayNode, lower, upper, flatOpacity=True):
    """
    MIP from white at `lower` to black at `upper` (see mipColorPoints). flatOpacity: every intensity fully opaque;
    the opacity points sit at the data minimum / maximum, as VTK sizes the GPU opacity table as (table range /
    smallest distance between points): points only at lower / upper on a volume with large values (Bq/mL, counts)
    would need millions of entries ("required texture size ... falling back to maximum allowed").
    Returns False when the display node has no volume property.
    """
    propertyNode = vrDisplayNode.GetVolumePropertyNode() if vrDisplayNode is not None else None
    if propertyNode is None:
        return False
    volumeNode = vrDisplayNode.GetVolumeNode()
    imageData = volumeNode.GetImageData() if volumeNode is not None else None
    dataRange = None
    if imageData is not None and imageData.GetNumberOfPoints() > 0:
        dataRange = imageData.GetScalarRange()
    colorFunction = propertyNode.GetVolumeProperty().GetRGBTransferFunction(0)
    colorFunction.RemoveAllPoints()
    for value, grey in mipColorPoints(lower, upper, dataRange):
        colorFunction.AddRGBPoint(value, grey, grey, grey)
    _setClamping(colorFunction)
    if flatOpacity:
        opacityLower, opacityUpper = lower, upper
        if dataRange is not None:
            opacityLower, opacityUpper = min(lower, dataRange[0]), max(upper, dataRange[1])
        scalarOpacity = propertyNode.GetScalarOpacity()
        scalarOpacity.RemoveAllPoints()
        scalarOpacity.AddPoint(opacityLower, 1.0)
        if opacityUpper > opacityLower:
            scalarOpacity.AddPoint(opacityUpper, 1.0)
        _setClamping(scalarOpacity)
    propertyNode.Modified()
    vrDisplayNode.Modified()
    return True


def greyRangeFromPoints(points):
    """(lower, upper) from MIP color points (value, grey): the last white and the first black point; None if
    the function is not a white-to-black ramp."""
    whites = [value for value, grey in points if grey >= 0.5]
    blacks = [value for value, grey in points if grey < 0.5]
    if not whites or not blacks:
        return None
    lower, upper = max(whites), min(blacks)
    return (lower, upper) if upper > lower else None


def mipGreyRange(vrDisplayNode):
    """The window (lower, upper) of a MIP made by setMipTransferFunctions (also the 2-point MIPs of older scenes)."""
    propertyNode = vrDisplayNode.GetVolumePropertyNode() if vrDisplayNode is not None else None
    if propertyNode is None:
        return None
    colorFunction = propertyNode.GetVolumeProperty().GetRGBTransferFunction(0)
    points = []
    for index in range(colorFunction.GetSize()):
        node = [0.0] * 6
        colorFunction.GetNodeValue(index, node)
        points.append((node[0], (node[1] + node[2] + node[3]) / 3.0))
    return greyRangeFromPoints(points)
