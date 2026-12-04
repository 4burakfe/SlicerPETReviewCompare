"""
Unit tests of the EponaLib helpers that do not need a scene: value detection, window math, ROI statistics and
formatting, model sidecars / catalog / downloads, layout XML (Epona and compare), time point registration (on synthetic
CTs), imaging time formatting, the shared keyboard shortcut dispatch, ROI set bookkeeping and the
module toolbar logic (with stand-ins for Qt).

In Slicer: the module's self test runs them ("Reload and Test" in developer mode, or ctest).
Outside Slicer (numpy needed; Slicer / Qt / VTK are replaced by stand-ins):
    cd Easy_fusion && python -m unittest EponaLib.tests -v
"""

import os
import sys
import hashlib
import pathlib
import shutil
import tempfile
import unittest
import xml.etree.ElementTree as ElementTree

try:
    import slicer  # noqa: F401  (inside Slicer)
except ImportError:  # plain Python: stand-ins so the modules import; only scene-free helpers are tested
    from unittest import mock
    for _name in ("qt", "ctk", "vtk", "slicer", "slicer.util"):
        sys.modules.setdefault(_name, mock.MagicMock())

    class _ObservationMixinStandIn:  # a real base class (a mock cannot be subclassed usefully)
        def __init__(self):
            pass

        def addObserver(self, *args, **kwargs):
            pass

        def removeObserver(self, *args, **kwargs):
            pass

        def removeObservers(self, *args, **kwargs):
            pass

    sys.modules["slicer.util"].VTKObservationMixin = _ObservationMixinStandIn

import numpy as np

_STAND_INS = "mock" in globals()   # plain Python run: qt / slicer are stand-ins

from . import (display, filters, layouts, measure, mippick, registration, roi, roiset, shortcuts, slicescroll,
               studyinfo, toolbar, values)


def _syntheticVolumes(seed=0):
    """Voxel samples like an SUV PET, the same PET in Bq/mL, a SPECT in counts and a low-count filtered SPECT."""
    rng = np.random.default_rng(seed)
    body = rng.gamma(2.0, 0.6, 200000)          # background SUV around 1.2
    lesions = rng.uniform(5, 25, 300)
    suv = np.concatenate([np.zeros(300000), body, lesions]).astype(np.float32)
    lowCounts = rng.poisson(np.concatenate([np.zeros(300000), body * 2, lesions * 2])).astype(np.float32)
    return {
        "suv": suv,
        "bqml": suv * 5300.0,
        "counts": rng.poisson(np.concatenate([np.zeros(300000), body * 20, lesions * 20])).astype(np.int16),
        "filteredLowCounts": (lowCounts + rng.normal(0, 0.3, lowCounts.size)).clip(0).astype(np.float32),
    }


class PetValueKindTest(unittest.TestCase):
    """classifyPetValues: SUV / Bq/mL / counts only when the evidence is sure."""

    @classmethod
    def setUpClass(cls):
        cls.stats = {name: values.summarizePetValues(v) for name, v in _syntheticVolumes().items()}

    def kind(self, **kwargs):
        return values.classifyPetValues(**kwargs).kind

    def test_metadata(self):
        s = self.stats
        self.assertEqual(self.kind(unitTexts=["{SUVbw}g/ml", "Standardized Uptake Value body weight"],
                                   stats=s["suv"]), values.VALUE_KIND_SUV)
        self.assertEqual(self.kind(dicomModality="PT", dicomUnits="BQML", stats=s["bqml"]), values.VALUE_KIND_BQML)
        self.assertEqual(self.kind(dicomModality="PT", dicomUnits="GML", stats=s["suv"]), values.VALUE_KIND_SUV)
        self.assertEqual(self.kind(dicomModality="NM", stats=s["counts"]), values.VALUE_KIND_COUNTS)
        # Loaded through the PET DICOM extension: the units win over the (Bq/mL) DICOM header
        self.assertEqual(self.kind(unitTexts=["{SUVbw}g/ml"], dicomModality="PT", dicomUnits="BQML",
                                   suvConverted=True, stats=s["suv"]), values.VALUE_KIND_SUV)

    def test_contradictions_are_rejected(self):
        self.assertIsNone(self.kind(unitTexts=["{SUVbw}g/ml"], stats=self.stats["bqml"]))
        self.assertIsNone(self.kind(dicomModality="PT", dicomUnits="BQML", stats=self.stats["suv"]))
        self.assertIsNone(self.kind(name="PET SUV", stats=self.stats["bqml"]))

    def test_values_alone(self):
        s = self.stats
        self.assertEqual(self.kind(stats=s["suv"], name="PET_AC"), values.VALUE_KIND_SUV)
        self.assertEqual(self.kind(name="Patient (SUVbw)", stats=values.summarizePetValues(
            np.round(_syntheticVolumes()["suv"]))), values.VALUE_KIND_SUV)
        # Bq/mL and counts are never guessed from values; SPECT is never taken for SUV
        self.assertIsNone(self.kind(stats=s["bqml"], name="pet"))
        self.assertIsNone(self.kind(stats=s["counts"], name="spect_bone"))
        self.assertIsNone(self.kind(stats=s["filteredLowCounts"], name="SPECT recon"))
        self.assertIsNone(self.kind(stats=None))

    def test_filtered_volumes_inherit(self):
        s = self.stats
        self.assertEqual(self.kind(storedKind=values.VALUE_KIND_SUV, stats=s["suv"]), values.VALUE_KIND_SUV)
        info = values.classifyPetValues(storedKind=values.VALUE_KIND_UNKNOWN, storedModality="SPECT",
                                        stats=s["filteredLowCounts"], name="x_pet_denoiser")
        self.assertIsNone(info.kind)
        self.assertEqual(info.modality, "SPECT")

    def test_units_and_windows(self):
        suv = values.classifyPetValues(stats=self.stats["suv"])
        counts = values.classifyPetValues(dicomModality="NM", stats=self.stats["counts"])
        unknown = values.classifyPetValues()
        self.assertEqual(values.valueKindUnit(suv.kind), "SUV")
        self.assertEqual(values.valueKindUnit(None), "")
        self.assertEqual(values.initialPetRange(suv, 25.0), (0.0, values.INITIAL_SUV_UPPER))
        self.assertEqual(values.initialPetRange(counts, 534.0), (0.0, 534.0))
        self.assertEqual(values.initialPetRange(unknown, 0.0), (0.0, 1.0))
        self.assertTrue(values.sameValueScale(suv, 25, suv, 8))
        self.assertFalse(values.sameValueScale(suv, 25, counts, 500))
        self.assertTrue(values.sameValueScale(counts, 500, counts, 700))
        self.assertFalse(values.sameValueScale(unknown, 500, unknown, 5000))


class WindowHelpersTest(unittest.TestCase):

    def test_percent_of_maximum(self):
        self.assertEqual(values.percentOfMaximum(200, 25), 50)
        self.assertIsNone(values.percentOfMaximum(0, 50))
        self.assertIsNone(values.percentOfMaximum(float("nan"), 50))

    def test_ct_detection_and_window_text(self):
        self.assertTrue(values.looksLikeCT(-1024))
        self.assertFalse(values.looksLikeCT(0))
        self.assertEqual(values.formatWindowInfoLine("CT", 400, 50), "CT  W 400  L 50")
        self.assertEqual(values.formatWindowInfoLine("PET", 10, 5, "SUV"), "PET  SUV 0–10")
        self.assertEqual(values.formatWindowInfoLine("SPECT/PET", 10, 5), "SPECT/PET  0–10")

    def test_shortcut_presets(self):
        self.assertEqual(values.windowPresetForView("slice", "EFAxialCT", "F5")[0], "ct")
        preset = values.windowPresetForView("threeD", None, "F7")
        self.assertEqual(preset[0], "pet")
        self.assertEqual(preset[2], 10.0)
        self.assertIsNone(values.windowPresetForView(None, None, "F5"))

    def test_percentile_window(self):
        window, level = values.percentileWindow(np.arange(101, dtype=float), 10, 90)
        self.assertAlmostEqual(window, 80.0)
        self.assertAlmostEqual(level, 50.0)
        self.assertIsNone(values.percentileWindow(np.ones(10), 10, 90))


class RoiTest(unittest.TestCase):

    def test_sphere_statistics(self):
        voxels = np.zeros((21, 21, 21), dtype=np.float32)
        voxels[10, 10, 10] = 10.0
        voxels[10, 10, 11] = 5.0
        voxels[10, 10, 12] = 3.0
        stats = roi.sphereStatisticsFromArray(voxels, np.eye(4), (10, 10, 10), 3.0,
                                              roi.THRESHOLD_RELATIVE, 40.0)
        self.assertEqual(stats["max"], 10.0)
        self.assertEqual(stats["segVoxels"], 2)          # 10 and 5 are >= 40 % of 10; 3 is not
        self.assertAlmostEqual(stats["segMean"], 7.5)
        absolute = roi.sphereStatisticsFromArray(voxels, np.eye(4), (10, 10, 10), 3.0, roi.THRESHOLD_ABSOLUTE, 2.5)
        self.assertEqual(absolute["segVoxels"], 3)
        self.assertIsNone(roi.sphereStatisticsFromArray(voxels, np.eye(4), (100, 100, 100), 3.0))

    def test_threshold_texts(self):
        self.assertEqual(roi.parseRoiThreshold(roi.formatRoiThreshold(roi.THRESHOLD_ABSOLUTE, 2.5)),
                         (roi.THRESHOLD_ABSOLUTE, 2.5))
        self.assertIsNone(roi.parseRoiThreshold("absolute -1"))
        self.assertEqual(roi.describeRoiThreshold(roi.THRESHOLD_ABSOLUTE, 2.5, "SUV"), "2.5 SUV")
        self.assertEqual(roi.describeRoiThreshold(roi.THRESHOLD_ABSOLUTE, 2.5), "2.5")
        self.assertEqual(roi.describeRoiThreshold(roi.THRESHOLD_RELATIVE, 40), "40%")

    def test_tsv_columns_follow_the_unit(self):
        stats = {"max": 5.0, "mean": 2.0, "volumeMl": 4.1, "segMean": 3.0, "mtvMl": 1.0, "tlg": 3.0,
                 "segVoxels": 5, "threshold": 2.0}
        rows = [("p1", "ROI-1", 10.0, stats, (roi.THRESHOLD_RELATIVE, 40), None)]
        suvHeader, suvRow = roi.formatRoiTableTsv(rows, {}, "pet", "", unit="SUV").splitlines()
        self.assertIn("SUVmax", suvHeader.split("\t"))
        self.assertEqual(suvRow.split("\t")[-1], "SUV")
        header, row = roi.formatRoiTableTsv(rows, {}, "pet", "").splitlines()
        self.assertNotIn("SUV", header)
        self.assertEqual(len(header.split("\t")), len(row.split("\t")))
        self.assertEqual(row.split("\t")[-1], "unknown")
        self.assertEqual(roi.defaultRoiExportFileName("PT 1", "T", isSuv=False), "PT_1_ROIs_T.tsv")
        self.assertEqual(roi.defaultRoiExportFileName("PT 1", "T"), "PT_1_SUV_ROIs_T.tsv")

    def test_label(self):
        label = roi.formatRoiLabel("ROI-1", {"max": 5.0, "segMean": None}, True, ("name", "max", "mean", "threshold"),
                                   10, (roi.THRESHOLD_ABSOLUTE, 2.5), unit="counts")
        self.assertEqual(label.splitlines(), ["ROI-1", "Max 5.00", "Mean -", "Thr 2.5 counts"])
        self.assertEqual(roi.formatRoiLabel("ROI-1", None, False, ("max",)), "(no PET)")

    def test_label_with_change(self):
        stats = {"max": 6.15, "segMean": 3.0, "mtvMl": 2.0, "tlg": 6.0}
        prior = {"max": 5.0, "segMean": 3.0, "mtvMl": 4.0, "tlg": 0.0}
        label = roi.formatRoiLabel("ROI-2", stats, True, ("name", "max", "mean", "mtv", "tlg"), prior=prior)
        self.assertEqual(label.split("\n"),
                         ["ROI-2", "Max 6.15 (+23%)", "Mean 3.00 (0%)", "MTV 2.00 mL (-50%)", "TLG 6.00"])
        self.assertEqual(roi.formatRoiLabel("ROI-2", stats, True, ("max",)), "Max 6.15")   # no prior: as before
        self.assertEqual(roi.percentChange(4.0, 0.0), "")
        self.assertEqual(roi.percentChange(None, 2.0), "")

    def test_match_rois(self):
        rois = [("a", (0.0, 0.0, 0.0), 10.0), ("b", (100.0, 0.0, 0.0), 10.0), ("c", (300.0, 0.0, 0.0), 10.0)]
        prior = [("x", (4.0, 3.0, 0.0), 10.0), ("y", (112.0, 0.0, 0.0), 15.0), ("z", (0.0, 8.0, 0.0), 10.0)]
        # a: x (5 mm) is closer than z (8 mm); b: y 12 mm away but within y's 15 mm radius; c: nothing near
        self.assertEqual(roi.matchRois(rois, prior), {"a": "x", "b": "y"})
        # each prior ROI used once, closest pair first: d (4.2 mm from x) takes x, a gets the next closest (z)
        twin = rois[:1] + [("d", (1.0, 0.0, 0.0), 10.0)]
        self.assertEqual(roi.matchRois(twin, prior[:1] + prior[2:]), {"d": "x", "a": "z"})
        self.assertEqual(roi.matchRois(rois, []), {})

    def test_match_rois_loose(self):
        # 18 mm apart, radius 10 / 8: no centre inside the other sphere, but the spheres overlap and nothing else is
        # near either of them: the same lesion
        rois = [("a", (0.0, 0.0, 0.0), 10.0)]
        prior = [("x", (18.0, 0.0, 0.0), 8.0)]
        self.assertEqual(roi.matchRois(rois, prior), {"a": "x"})
        # small ROIs 15 mm apart: within the 20 mm loose minimum
        self.assertEqual(roi.matchRois([("a", (0.0, 0.0, 0.0), 4.0)], [("x", (15.0, 0.0, 0.0), 4.0)]), {"a": "x"})
        # far apart (spheres do not touch): no match
        self.assertEqual(roi.matchRois(rois, [("x", (30.0, 0.0, 0.0), 8.0)]), {})
        # a second older ROI also near a: could be either lesion, so no loose match
        self.assertEqual(roi.matchRois(rois, prior + [("y", (-17.0, 0.0, 0.0), 8.0)]), {})
        # b is near x only, but x is also near a (matched to z in the first step): still too close to call
        rois2 = [("a", (0.0, 0.0, 0.0), 10.0), ("b", (30.0, 0.0, 0.0), 10.0)]
        prior2 = [("z", (2.0, 0.0, 0.0), 10.0), ("x", (16.0, 0.0, 0.0), 6.0)]
        self.assertEqual(roi.matchRois(rois2, prior2), {"a": "z"})


class FilterModelTest(unittest.TestCase):

    def setUp(self):
        self.folder = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.folder, ignore_errors=True)

    def test_sidecar(self):
        params, notes = filters.parseFilterMetadata(
            "dual_channel:false\narchitecture:SwinUNETR\nvoxel_spacing:[2,2,2]\nblock_size:(64,64,64)\n"
            "SUVmax Bias: -0.28 g/mL\n")
        self.assertEqual(params["voxel_spacing"], (2.0, 2.0, 2.0))
        self.assertFalse(params["dont_resample"])
        self.assertEqual(filters.filterSuvNotes(notes), ["SUVmax Bias: -0.28 g/mL"])
        self.assertEqual(filters.guessFilterTarget("CT_superres24.pth", params), filters.FILTER_TARGET_CT)
        self.assertEqual(filters.guessFilterTarget("pet_denoiser_x14w3.pth", params), filters.FILTER_TARGET_PET)

    def test_catalog_merge(self):
        builtIn = filters.mergePublishedModelCatalog()
        self.assertEqual(len(builtIn), len(filters.FILTER_PUBLISHED_MODELS))
        release = {"assets": [
            {"name": "pet_denoiser_std_char.pth", "size": 80995179, "browser_download_url": "u1"},
            {"name": "pet_denoiser_std_char.txt", "size": 676, "browser_download_url": "u1t"},
            {"name": "pet_denoiser_x14w3.pth", "size": 123, "browser_download_url": "u2"},
            {"name": "new_model.pth", "size": 55, "browser_download_url": "u3", "digest": "sha256:ABCDEF"},
        ]}
        merged = filters.mergePublishedModelCatalog({"Models": filters.parseReleaseAssets(release)})
        self.assertNotIn("pet_denoiser_x19w1_5.pth", merged)               # removed from the release
        self.assertIsNone(merged["pet_denoiser_x14w3.pth"]["sha256"])      # replaced: old checksum dropped
        self.assertTrue(merged["pet_denoiser_std_char.pth"]["sha256"])     # unchanged: checksum kept
        self.assertEqual(merged["new_model.pth"]["sha256"], "abcdef")
        self.assertIn("CT_superres24.pth", merged)                         # other release not read: kept

    def test_listing_uses_own_copies(self):
        catalog = {"a.pth": {"name": "a.pth", "tag": "Models", "kind": "Denoising", "size": 4, "sha256": None,
                             "url": "", "sidecarUrl": None}}
        own = os.path.join(self.folder, "own")
        os.makedirs(own)
        pathlib.Path(own, "a.pth").write_bytes(b"1234")
        pathlib.Path(own, "mine.pth").write_bytes(b"x")
        entries = {e["key"]: e for e in filters.listFilterModels(catalog, os.path.join(self.folder, "cache"), own)}
        self.assertTrue(entries["published/a.pth"]["available"])
        self.assertTrue(entries["published/a.pth"]["path"].startswith(own))
        self.assertIn("custom/mine.pth", entries)
        self.assertNotIn("custom/a.pth", entries)

    def test_download_checks_and_cancel(self):
        source = os.path.join(self.folder, "model.bin")
        data = os.urandom(3 * filters.FILTER_DOWNLOAD_CHUNK_BYTES + 17)
        pathlib.Path(source).write_bytes(data)
        url = pathlib.Path(source).as_uri()
        target = os.path.join(self.folder, "cache", "model.pth")
        logic = filters.Easy_fusionFilterLogic
        logic.downloadFile(url, target, len(data), hashlib.sha256(data).hexdigest())
        self.assertEqual(pathlib.Path(target).read_bytes(), data)
        with self.assertRaises(OSError):
            logic.downloadFile(url, target + "2", len(data), "00" * 32)

        def cancel(text, done, total, detail):
            if done > 0:
                raise filters.FilterCancelled()
        with self.assertRaises(filters.FilterCancelled):
            logic.downloadFile(url, target + "3", len(data), None, report=cancel)
        leftovers = [n for n in os.listdir(os.path.dirname(target)) if n != "model.pth"]
        self.assertEqual(leftovers, [])  # no partial files

    def test_job_size(self):
        params = dict(filters.FILTER_DEFAULT_PARAMETERS, voxel_spacing=(2.0, 2.0, 2.0), dont_resample=False,
                      block_size=(64, 64, 64))
        job = filters.filterJobSize((200, 200, 300), (4.0, 4.0, 2.0), params)
        self.assertEqual(job["shape"], (300, 400, 400))
        self.assertGreater(job["windows"], 0)


class LayoutTest(unittest.TestCase):

    def test_layout_xml(self):
        for singleScreenSafe in (False, True):
            descriptions = layouts.buildLayoutDescriptions(singleScreenSafe)
            for layoutID in (layouts.LAYOUT_AXIAL_FOUR_UP_ID, layouts.LAYOUT_TWO_BY_TWO_ID,
                             layouts.LAYOUT_CT_FUSION_PET_3D_ID) + layouts.DUAL_MONITOR_LAYOUT_IDS:
                ElementTree.fromstring(descriptions[layoutID])  # well-formed XML
        self.assertIn(layouts.GO_DEFAULT_LAYOUT_ID, layouts.CUSTOM_LAYOUT_IDS)
        self.assertIn(layouts.LAYOUT_FOUR_UP_ID, layouts.EASYFUSION_LAYOUT_IDS)

    def test_field_of_view(self):
        self.assertEqual(layouts.fieldOfViewForTarget((300.0, 200.0, 1.0), (600, 300)), (300.0, 150.0, 1.0))
        self.assertIsNone(layouts.fieldOfViewForTarget((300.0, 200.0, 1.0), (0, 300)))

    def test_mip_parallel_scale(self):
        self.assertEqual(layouts.rasExtents((-300, 300, -200, 200, -900, 100)), (600.0, 400.0, 1000.0))
        self.assertIsNone(layouts.rasExtents((0, 0, 0, 10, 0, 10)))
        # square view: the 1000 mm height decides (a 400 x 800 view: the 600 mm width, 300 mm x 2)
        self.assertAlmostEqual(layouts.mipParallelScale((600.0, 400.0, 1000.0), (800, 800), margin=1.0), 500.0)
        self.assertAlmostEqual(layouts.mipParallelScale((600.0, 400.0, 1000.0), (400, 800), margin=1.0), 600.0)
        # wide, short view (brain): the 300 mm width decides: half width 150 mm at 2:1 -> half height 75 mm
        self.assertAlmostEqual(layouts.mipParallelScale((300.0, 250.0, 120.0), (800, 400), margin=1.0), 150.0 / 2)
        self.assertAlmostEqual(layouts.mipParallelScale((300.0, 250.0, 200.0), (800, 400), margin=1.0), 100.0)
        self.assertIsNone(layouts.mipParallelScale((300.0, 250.0, 200.0), (0, 400)))
        self.assertIsNone(layouts.mipParallelScale(None, (800, 400)))


def _phantomCt(shape, spacing, origin, bodyShift=(0.0, 0.0, 0.0), seed=0):
    """
    Small CT-like body [k, j, i] on an axis-aligned RAS grid: head with skull, neck, trunk with lungs and spine,
    legs, and a CT table on every slice. bodyShift moves the anatomy (mm, RAS). Returns (voxels, IJK-to-RAS).
    """
    rng = np.random.default_rng(seed)
    nk, nj, ni = shape
    r = origin[0] + spacing[0] * np.arange(ni) - bodyShift[0]
    a = origin[1] + spacing[1] * np.arange(nj) - bodyShift[1]
    s = origin[2] + spacing[2] * np.arange(nk) - bodyShift[2]
    S, A, R = np.meshgrid(s, a, r, indexing="ij")
    A = A - 20.0
    voxels = np.full(shape, -1000.0, dtype=np.float32)
    head = R ** 2 + A ** 2 + (S + 90) ** 2 <= 95 ** 2
    body = (head | (((R / 60) ** 2 + (A / 60) ** 2 <= 1) & (S >= -250) & (S < -180))
            | (((R / 170) ** 2 + (A / 110) ** 2 <= 1) & (S < -250) & (S > -1000))
            | ((((R - 90) / 70) ** 2 + (A / 70) ** 2 <= 1) | (((R + 90) / 70) ** 2 + (A / 70) ** 2 <= 1)) & (S <= -1000))
    voxels[body] = 40.0
    voxels[(((np.abs(R) - 80) / 60) ** 2 + (A / 70) ** 2 + ((S + 400) / 130) ** 2) <= 1] = -800.0
    voxels[(R ** 2 + (A + 70) ** 2 <= 15 ** 2) & (S < -180) & (S > -1000)] = 700.0
    voxels[head & (R ** 2 + A ** 2 + (S + 90) ** 2 >= 85 ** 2)] = 900.0
    voxels[(np.abs(A + 125) <= 4) & (np.abs(R) <= 230)] = 200.0  # table, also above the head
    voxels += rng.normal(0, 15.0, shape).astype(np.float32)
    matrix = np.diag([spacing[0], spacing[1], spacing[2], 1.0])
    matrix[:3, 3] = origin
    return voxels, matrix


class RegistrationTest(unittest.TestCase):
    """Time point 1 -> 2 translation: initial alignment (numpy) and refinement (SimpleITK, when available)."""

    @classmethod
    def setUpClass(cls):
        # Time point 2: whole body, 4 x 4 x 4 mm. Time point 1: vertex to thigh, other grid, anatomy shifted.
        cls.fixed = _phantomCt((440, 75, 125), (4.0, 4.0, 4.0), (-250.0, -150.0, -1750.0), seed=1)
        cls.trueShift = np.array([12.0, -7.0, 25.0])  # TP1 anatomy position relative to TP2
        cls.moving = _phantomCt((300, 60, 100), (5.0, 5.0, 4.0), (-280.0, -120.0, -1150.0 + 25.0),
                                bodyShift=cls.trueShift, seed=2)

    def test_sampling(self):
        matrix = np.diag([0.98, 0.98, 3.0, 1.0])
        self.assertEqual(registration.samplingSteps(matrix), (4, 4, 1))
        voxels = np.zeros((10, 20, 30))
        small, smallMatrix = registration.subsampleVolume(voxels, matrix, (4, 4, 1))
        self.assertEqual(small.shape, (10, 5, 8))
        np.testing.assert_allclose(np.diag(smallMatrix)[:3], (3.92, 3.92, 3.0))

    def test_table_is_not_body(self):
        mask = np.zeros((5, 40, 40), dtype=bool)
        mask[:, 10:30, 10:30] = True   # body
        mask[:, 35:37, :] = True       # thin table
        eroded = registration.erodeInPlane(mask)
        self.assertFalse(eroded[:, 35:37, :].any())
        self.assertTrue(eroded[:, 15:25, 15:25].all())

    def test_initial_alignment(self):
        movingPoints, movingVolume = registration.bodyPoints(self.moving[0], self.moving[1], True)
        fixedPoints, fixedVolume = registration.bodyPoints(self.fixed[0], self.fixed[1], True)
        shift, info = registration.initialTranslation(movingPoints, fixedPoints, movingVolume, fixedVolume)
        np.testing.assert_allclose(shift, -self.trueShift, atol=6.0)  # within about a voxel or two
        self.assertGreater(info["commonLength"], 1000.0)
        with self.assertRaises(ValueError):
            registration.initialTranslation(np.zeros((5, 3)), fixedPoints)

    def test_refinement(self):
        try:
            import SimpleITK  # noqa: F401
        except ImportError:
            self.skipTest("SimpleITK is not available")
        result = registration.registerArrays(self.moving[0], self.moving[1], self.fixed[0], self.fixed[1])
        np.testing.assert_allclose(result["shift"], -self.trueShift, atol=2.0)
        self.assertLessEqual(result["finalMetric"], result["initialMetric"] + 1e-9)

    def test_manual_adjustment_helpers(self):
        self.assertEqual(registration.shiftSliderRange(12.0, 10.0, 50.0), (-40.0, 60.0))   # within: anchored
        self.assertEqual(registration.shiftSliderRange(75.4, 10.0, 50.0), (25.0, 125.0))   # outside: re-centred
        np.testing.assert_allclose(registration.parseShift("1.5 -2 30"), (1.5, -2.0, 30.0))
        self.assertIsNone(registration.parseShift(""))
        self.assertIsNone(registration.parseShift("1 2"))
        self.assertIsNone(registration.parseShift("1 nan 2"))

    def test_ras_lps(self):
        np.testing.assert_allclose(registration.rasToLps((1.0, 2.0, 3.0)), (-1.0, -2.0, 3.0))
        np.testing.assert_allclose(registration.translationMatrix((1, 2, 3))[:3, 3], (1, 2, 3))
        self.assertEqual(registration.formatShift((1.0, -2.25, 0.0)), "R +1.0, A -2.2, S +0.0 mm")


class CompareLayoutTest(unittest.TestCase):

    @staticmethod
    def _viewNames(xmlText):
        return [item.get("name") or item.get("singletontag")
                for item in ElementTree.fromstring(xmlText).iter("view")]

    def test_compare_layout_xml(self):
        for singleScreenSafe in (False, True):
            descriptions = layouts.buildCompareLayoutDescriptions(singleScreenSafe)
            self.assertEqual(set(descriptions), set(layouts.COMPARE_LAYOUT_IDS))
            for layoutID, xmlText in descriptions.items():
                names = self._viewNames(xmlText)
                dualMonitor = layoutID in layouts.COMPARE_DUAL_MONITOR_LAYOUT_IDS and not singleScreenSafe
                rowsID = (layouts.COMPARE_SINGLE_SCREEN_FALLBACK_LAYOUT_ID
                          if layoutID in layouts.COMPARE_DUAL_MONITOR_LAYOUT_IDS else layoutID)
                # columns x 2 time points (3 columns per monitor in the dual monitor layout)
                expected = 12 if dualMonitor else 2 * len(layouts._COMPARE_SINGLE_WINDOW_ROWS[rowsID])
                self.assertEqual(len(names), expected, layoutID)
                self.assertEqual(len(set(names)), expected, layoutID)
                self.assertTrue(all(layouts.isCompareView(name) for name in names), names)
                self.assertEqual(sorted(layouts.compareViewTimePoint(name) for name in names),
                                 [1] * (expected // 2) + [2] * (expected // 2))
        self.assertIn(layouts.COMPARE_DEFAULT_LAYOUT_ID, layouts.COMPARE_LAYOUT_IDS)
        self.assertTrue(set(layouts.COMPARE_DUAL_MONITOR_LAYOUT_IDS) <= set(layouts.COMPARE_LAYOUT_IDS))
        self.assertFalse(set(layouts.COMPARE_LAYOUT_IDS) & set(layouts.CUSTOM_LAYOUT_IDS))

    def test_newer_study_in_top_row(self):
        for topTimePoint in (1, 2):
            for singleScreenSafe in (False, True):
                for layoutID, xmlText in layouts.buildCompareLayoutDescriptions(singleScreenSafe, topTimePoint).items():
                    names = self._viewNames(xmlText)
                    perRow = len(names) // (4 if len(names) == 12 else 2)
                    self.assertEqual({layouts.compareViewTimePoint(n) for n in names[:perRow]}, {topTimePoint}, layoutID)
                    self.assertEqual({layouts.compareViewTimePoint(n) for n in names[perRow:2 * perRow]},
                                     {3 - topTimePoint}, layoutID)
        self.assertEqual(layouts.buildCompareLayoutDescriptions(False),
                         layouts.buildCompareLayoutDescriptions(False, layouts.COMPARE_DEFAULT_TOP_TIME_POINT))
        top = layouts.compareTopTimePoint
        self.assertEqual(top("2025-01-10 09:00", "2026-03-14 10:32"), 2)   # time point 2 newer
        self.assertEqual(top("2026-03-14", "2025-01-10"), 1)                 # time point 1 newer
        self.assertEqual(top("2026-03-14 08:00", "2026-03-14 14:00"), 2)   # same day: by the time
        self.assertEqual(top("2026-03-14 14:00", "2026-03-14 08:00"), 1)
        self.assertEqual(top("2026-03-14", "2026-03-14 08:00"), layouts.COMPARE_DEFAULT_TOP_TIME_POINT)
        self.assertEqual(top("", "2026-03-14"), layouts.COMPARE_DEFAULT_TOP_TIME_POINT)
        self.assertEqual(layouts.COMPARE_DEFAULT_TOP_TIME_POINT, 2)

    def test_dual_monitor_views(self):
        xmlText = layouts.buildCompareLayoutDescriptions(False)[layouts.COMPARE_DUAL_MONITOR_LAYOUT_IDS[0]]
        names = set(self._viewNames(xmlText))
        for timePoint in (1, 2):
            for content in ("AxCT", "AxFus", "AxPET", "MIP", "CorFus", "CorPET"):
                self.assertIn(layouts.compareViewName(timePoint, content), names)
        self.assertIn(layouts.COMPARE_DUAL_MONITOR_WINDOW_TITLE, xmlText)

    def test_compare_view_names(self):
        self.assertFalse(layouts.isCompareView("Red"))
        self.assertFalse(layouts.isCompareView(None))
        self.assertTrue(layouts.isCompareView("EpCmp2AxFus"))
        self.assertEqual(layouts.compareViewTimePoint("EpCmp2AxFus"), 2)
        self.assertIsNone(layouts.compareViewTimePoint("Red"))


@unittest.skipUnless(_STAND_INS, "uses the slicer stand-in")
class HoverDeleteTest(unittest.TestCase):

    def setUp(self):
        import slicer
        self.displayClass = slicer.vtkMRMLMarkupsDisplayNode
        self.displayClass.ComponentNone, self.displayClass.ComponentControlPoint = 0, 1
        self.displayClass.ComponentLine = 5

    def _node(self, component, index, points=2):
        node = mock.Mock()
        node.GetNumberOfControlPoints.return_value = points
        node.GetDisplayNode.return_value.GetActiveComponentType.return_value = component
        node.GetDisplayNode.return_value.GetActiveComponentIndex.return_value = index
        return node

    def test_hovered_control_point(self):
        self.assertEqual(measure.hoveredControlPoint(self._node(1, 1)), 1)
        self.assertIsNone(measure.hoveredControlPoint(self._node(0, -1)))          # nothing under the mouse
        self.assertIsNone(measure.hoveredControlPoint(self._node(1, 5)))           # stale index
        self.assertIsNone(measure.hoveredControlPoint(self._node(5, -1)))          # line: not a point
        self.assertEqual(measure.hoveredControlPoint(self._node(5, -1), ("ComponentControlPoint", "ComponentLine")),
                         0)
        self.assertIsNone(measure.hoveredControlPoint(None))

    def test_ruler_key_is_reserved(self):
        self.assertIn("D", shortcuts.usedKeys())
        self.assertEqual(measure.RULER_SHORTCUT_KEY, "D")


class MipZoomTest(unittest.TestCase):

    def test_keep_mip_zoom_copies_the_parallel_scale(self):
        camera = mock.Mock()
        camera.GetParallelProjection.return_value = True
        camera.GetParallelScale.return_value = 512.5
        view = mock.Mock()
        view.renderWindow.return_value.GetRenderers.return_value.GetFirstRenderer.return_value \
            .GetActiveCamera.return_value = camera
        viewNode = mock.Mock()
        viewNode.GetFieldOfView.return_value = 200.0
        display.keepMipZoom(view, viewNode)
        viewNode.SetFieldOfView.assert_called_once_with(512.5)
        camera.GetParallelProjection.return_value = False          # perspective view: nothing to keep
        viewNode.reset_mock()
        display.keepMipZoom(view, viewNode)
        viewNode.SetFieldOfView.assert_not_called()
        display.keepMipZoom(None, viewNode)                          # no view: no error


class StudyInfoTest(unittest.TestCase):

    def test_format_dicom_date_time(self):
        self.assertEqual(studyinfo.formatDicomDateTime("20260314", "103215.000000"), "2026-03-14 10:32")
        self.assertEqual(studyinfo.formatDicomDateTime("20260314", ""), "2026-03-14")
        self.assertEqual(studyinfo.formatDicomDateTime("2026.03.14", "0932"), "2026-03-14 09:32")
        self.assertEqual(studyinfo.formatDicomDateTime("20261314", "1000"), "")   # month 13
        self.assertEqual(studyinfo.formatDicomDateTime("", "1000"), "")
        self.assertEqual(studyinfo.formatDicomDateTime("20260314", "2599"), "2026-03-14")   # invalid time dropped

    def test_date_from_name(self):
        self.assertEqual(studyinfo.dateFromName("PET_2026-03-14_WB"), "2026-03-14")
        self.assertEqual(studyinfo.dateFromName("7: PET AC 20250901"), "2025-09-01")
        self.assertEqual(studyinfo.dateFromName("series 123456789"), "")
        self.assertEqual(studyinfo.dateFromName("PET 20261399"), "")
        self.assertEqual(studyinfo.dateFromName(None), "")

    def test_label(self):
        self.assertEqual(studyinfo.labelWithTime("PET", "2026-03-14 10:32"), "PET (14-03-2026 10:32)")
        self.assertEqual(studyinfo.labelWithTime("PET", "2026-03-14"), "PET (14-03-2026)")
        self.assertEqual(studyinfo.displayTime("2026-03-14 10:32"), "14-03-2026 10:32")
        self.assertEqual(studyinfo.displayTime(""), "")
        self.assertEqual(studyinfo.labelWithTime("PET", ""), "PET")


class ShortcutDispatchTest(unittest.TestCase):

    def test_predicate_handlers_first(self):
        fallback, compare = (lambda: "fallback"), (lambda: "compare")
        handlers = {"Easy_fusion": (fallback, None), "EponaCompare": (compare, lambda: True)}
        self.assertIs(shortcuts.chooseHandler(handlers), compare)
        handlers["EponaCompare"] = (compare, lambda: False)
        self.assertIs(shortcuts.chooseHandler(handlers), fallback)
        self.assertIsNone(shortcuts.chooseHandler({"EponaCompare": (compare, lambda: False)}))
        self.assertIsNone(shortcuts.chooseHandler({}))

    def test_failing_predicate_is_skipped(self):
        def broken():
            raise RuntimeError("no view")
        fallback = (lambda: None)
        with self.assertLogs(level="ERROR"):
            self.assertIs(shortcuts.chooseHandler({"A": (print, broken), "B": (fallback, None)}), fallback)


class _FakeNode:
    """Just the attribute API of an MRML node."""

    def __init__(self):
        self.attributes = {}

    def GetAttribute(self, name):
        return self.attributes.get(name)

    def SetAttribute(self, name, value):
        self.attributes[name] = value

    def RemoveAttribute(self, name):
        self.attributes.pop(name, None)

    def GetAttributeNames(self):
        return list(self.attributes)


class RoiSetTest(unittest.TestCase):

    def test_per_roi_settings(self):
        node, RoiSet = _FakeNode(), roiset.SphereRoiSet
        self.assertEqual(RoiSet.getRadius(node, "p1", 7.5), 7.5)       # default is stored
        RoiSet.setRadius(node, "p1", 12)
        self.assertEqual(RoiSet.getRadius(node, "p1", 7.5), 12.0)
        self.assertEqual((RoiSet.getNumber(node, "p1"), RoiSet.getNumber(node, "p2"), RoiSet.getNumber(node, "p1")),
                         (1, 2, 1))
        self.assertEqual(RoiSet.getThreshold(node, "p1", (roi.THRESHOLD_RELATIVE, 40)), (roi.THRESHOLD_RELATIVE, 40.0))
        RoiSet.setThreshold(node, "p1", roi.THRESHOLD_ABSOLUTE, 2.5)
        self.assertEqual(RoiSet.getThreshold(node, "p1", (roi.THRESHOLD_RELATIVE, 40)), (roi.THRESHOLD_ABSOLUTE, 2.5))
        self.assertEqual(RoiSet.getOrigin(node, "p1"), roi.ROI_ORIGIN_USER)
        color = RoiSet.getColor(node, "p1")
        self.assertEqual(RoiSet.getColor(node, "p1"), color)             # stored once, stable
        # Same attribute names as scenes saved by earlier Epona versions
        self.assertEqual(node.GetAttribute("EasyFusion.RoiRadius_p1"), "12")
        self.assertEqual(node.GetAttribute("EasyFusion.RoiNextNumber"), "3")

    def test_node_tags(self):
        compareSet = roiset.SphereRoiSet("TP1", "TP1", lambda: None)
        node = _FakeNode()
        compareSet._tag(node, roiset.ROLE_HANDLES)
        self.assertEqual(node.attributes, {roiset.ROI_SET_ATTRIBUTE: "TP1", roiset.ROI_ROLE_ATTRIBUTE: "handles"})
        eponaSet = roiset.SphereRoiSet("Epona", "SUV", lambda: None,
                                       roleAttributes={roiset.ROLE_POINTS: "EasyFusion.SUVROIList"})
        node = _FakeNode()
        eponaSet._tag(node, roiset.ROLE_POINTS)
        self.assertEqual(node.attributes, {"EasyFusion.SUVROIList": "1"})
        self.assertIsNone(eponaSet.viewNodeIDs)                         # views left alone until setViews


class _FakeSignalWidget:
    """Stand-in for the few Qt widget calls the toolbar makes."""

    def __init__(self, *args):
        self.visible, self.checked, self.toolTip, self.icon, self._slots = True, False, "", None, {}

    def connect(self, signal, slot):
        self._slots[signal] = slot

    def click(self):
        if getattr(self, "checkable", False):
            self.checked = not self.checked
        self._slots["clicked()"]()

    def blockSignals(self, block):
        return False

    def setToolTip(self, text):
        self.toolTip = text

    def setIcon(self, icon):
        self.icon = icon

    def setCheckable(self, checkable):
        self.checkable = checkable

    def setVisible(self, visible):
        self.visible = bool(visible)

    def isVisible(self):
        return self.visible

    def show(self):
        self.visible = True

    def hide(self):
        self.visible = False

    def __getattr__(self, name):   # setIconSize, setAutoRaise, setStyleSheet, ...: accepted and ignored
        if name.startswith("set") or name in ("deleteLater",):
            return lambda *args, **kwargs: None
        raise AttributeError(name)


class _FakeToolBar(_FakeSignalWidget):
    def __init__(self, *args):
        super().__init__()
        self.actions = []

    def toggleViewAction(self):
        return _FakeSignalWidget()

    def addWidget(self, widget):
        action = _FakeSignalWidget()
        action.widget = widget
        self.actions.append(action)
        return action

    def addSeparator(self):
        return self.addWidget(None)


class _FakeMainWindow:
    def __init__(self):
        self.toolBars = []

    def addToolBarBreak(self, *args):
        pass

    def addToolBar(self, area, toolBar):
        self.toolBars.append(toolBar)

    def removeToolBarBreak(self, toolBar):
        pass

    def removeToolBar(self, toolBar):
        self.toolBars.remove(toolBar)


class ToolbarTest(unittest.TestCase):
    """EponaToolBar logic with stand-ins for Qt and Slicer (no window is created)."""

    def setUp(self):
        from types import SimpleNamespace
        from unittest import mock
        self.settings = {}
        settings = self.settings

        class FakeSettings:
            def value(self, key, default=None):
                return settings.get(key, default)

            def setValue(self, key, value):
                settings[key] = value

        self.mainWindow, self.dock = _FakeMainWindow(), _FakeSignalWidget()
        self.selectedModule = "TestModule"
        self.layout = SimpleNamespace(layout=7504)
        fakeQt = SimpleNamespace(
            QToolBar=_FakeToolBar, QToolButton=_FakeSignalWidget, QLabel=_FakeSignalWidget, QIcon=lambda *a: ("icon", a),
            QSize=lambda *a: a, QSettings=FakeSettings,
            Qt=SimpleNamespace(TopToolBarArea=4, ToolButtonIconOnly=0, ToolButtonTextOnly=1, NoFocus=0))
        fakeSlicer = SimpleNamespace(
            util=SimpleNamespace(mainWindow=lambda: self.mainWindow, findChild=lambda widget, name: self.dock,
                                 findChildren=lambda widget, name="": [], showStatusMessage=lambda *a: None,
                                 selectedModule=lambda: self.selectedModule),
            app=SimpleNamespace(layoutManager=lambda: self.layout))
        self.patches = [mock.patch.object(toolbar, "qt", fakeQt), mock.patch.object(toolbar, "slicer", fakeSlicer),
                        mock.patch.object(toolbar, "loadIcon", lambda name: ("icon", name))]
        for patch in self.patches:
            patch.start()
        self.enabledChanges = []
        self.bar = toolbar.EponaToolBar("TestToolBar", "Test", moduleName="TestModule",
                                        onEnabledChanged=self.enabledChanges.append)
        self.assertTrue(self.bar.build())

    def tearDown(self):
        for patch in self.patches:
            patch.stop()

    def test_shown_only_in_module_and_panel_restored(self):
        bar = self.bar
        bar.addWindowButtons()
        self.assertFalse(bar.toolBar.isVisible())                   # hidden until the module is entered
        bar.enter()
        self.assertTrue(bar.toolBar.isVisible())
        bar._panelButton.click()                                    # hide the module panel
        self.assertFalse(self.dock.isVisible())
        self.assertEqual(bar._panelButton.icon, ("icon", "panel_show"))
        bar.exit()                                                  # leaving the module: panel back, toolbar hidden
        self.assertTrue(self.dock.isVisible())
        self.assertFalse(bar.toolBar.isVisible())
        bar.destroy()
        self.assertEqual(self.mainWindow.toolBars, [])

    def test_hide_toolbar_button(self):
        bar = self.bar
        bar.addWindowButtons()
        bar.enter()
        bar.setPanelVisible(False)
        hideButton = bar.toolBar.actions[-1].widget
        hideButton.click()
        self.assertFalse(bar.toolBar.isVisible())
        self.assertTrue(self.dock.isVisible())          # the panel comes back: its checkbox turns the toolbar on again
        self.assertEqual(self.enabledChanges, [False])
        self.assertFalse(toolbar.isToolbarEnabled())
        bar.exit()
        bar.enter()
        self.assertFalse(bar.toolBar.isVisible())       # remembered
        bar.setEnabled(True)
        self.assertTrue(bar.toolBar.isVisible() and toolbar.isToolbarEnabled())

    def test_groups_layouts_rotation(self):
        bar = self.bar
        clicked = []
        bar.addPresetButton("preset_suv_5", "SUV 0-5", lambda: clicked.append("suv"), group="suv")
        bar.addPresetButton("preset_pct_10", "10%", lambda: clicked.append("pct"), group="percent")
        bar.setGroupVisible("suv", False)
        self.assertEqual([a.isVisible() for a in bar.toolBar.actions], [False, True])
        layoutsChosen = []

        def chooseLayout(layoutID):
            layoutsChosen.append(layoutID)
            self.layout.layout = layoutID
        bar.addLayoutButtons([(7501, "layout_axial_four_up", "A"), (7504, "layout_ct_fusion_pet_3d", "B")], chooseLayout)
        bar.setCurrentLayout(7504)
        self.assertEqual([bar._layoutButtons[i].checked for i in (7501, 7504)], [False, True])
        bar._layoutButtons[7501].click()
        self.assertEqual(layoutsChosen, [7501])
        self.assertEqual([bar._layoutButtons[i].checked for i in (7501, 7504)], [True, False])
        bar._layoutButtons[7501].click()                # clicking the current layout keeps it checked
        self.assertTrue(bar._layoutButtons[7501].checked)
        rotations = []
        bar.addRotationButton(rotations.append)
        bar._rotationButton.click()
        self.assertEqual(rotations, [True])
        bar.setRotating(False)
        self.assertFalse(bar._rotationButton.checked)
        legendStates = []
        bar.addLegendButton(legendStates.append)
        bar.setLegendShown(True)
        bar._legendButton.click()                       # shown -> hide
        self.assertEqual(legendStates, [False])
        bar.setLegendShown(True)
        self.assertTrue(bar._legendButton.checked)

    def test_every_preset_and_layout_has_an_icon(self):
        import os
        names = ([toolbar.CT_PRESET_ICONS[text] for text, *_ in values.CT_WINDOW_PRESETS]
                 + [toolbar.SUV_PRESET_ICONS[upper] for _, upper, _ in values.PET_SUV_PRESETS]
                 + [toolbar.PERCENT_PRESET_ICONS[p] for p in values.SPECT_PERCENT_OF_MAX_PRESETS]
                 + [toolbar.MRI_PRESET_ICONS[text] for text, *_ in values.MRI_PERCENTILE_PRESETS]
                 + [toolbar.LAYOUT_ICONS[i] for i in layouts.EASYFUSION_LAYOUT_IDS + layouts.COMPARE_LAYOUT_IDS]
                 + ["go", "panel_hide", "panel_show", "mip_rotate", "toolbar_hide", "color_legend", "ruler"])
        for name in names:
            self.assertTrue(os.path.exists(toolbar.iconPath(name)), name)

    def test_show_button_works_without_enter(self):
        """'Show Toolbar' shows it while the module is selected, even if enter() was never reached."""
        bar = self.bar
        toolbar.setToolbarEnabledSetting(False)
        self.selectedModule = "OtherModule"
        bar.setEnabled(True)
        self.assertFalse(bar.toolBar.isVisible())        # never shown for another module
        self.selectedModule = "TestModule"
        bar.setEnabled(True)
        self.assertTrue(bar.toolBar.isVisible() and bar.isShown())
        bar.setEnabled(False)
        self.assertFalse(bar.isShown())

    def test_ruler_button(self):
        class Ruler:
            onPlacingChanged = None
            calls = []

            def setPlacing(self, placing):
                self.calls.append(placing)
                self.onPlacingChanged(placing)

            def deleteAll(self):
                pass

        ruler = Ruler()
        button = self.bar.addRulerButton(ruler)
        button.click()                                   # pressed: start placing
        self.assertEqual(ruler.calls, [True])
        self.assertTrue(button.checked)
        ruler.onPlacingChanged(False)                    # line finished (or Esc): the button pops up
        self.assertFalse(button.checked)

    def test_text_buttons(self):
        views = []
        button = self.bar.addTextButton("A", "Anterior", lambda: views.append(3))
        button.click()
        self.assertEqual(views, [3])

    def test_color_swatch_functions(self):
        class Table:   # color table: read entry by entry
            def IsA(self, name):
                return name == "vtkMRMLColorTableNode"

            def GetNumberOfColors(self):
                return 3

            def GetColor(self, index, rgba):
                rgba[:] = [(0.0, 0, 0, 1), (0.5, 0, 0, 1), (1.0, 0, 0, 1)][index]
                return True

        class LookupTableLike:   # like vtkLookupTable in Python: only GetColor(value, rgb)
            def GetRange(self):
                return (0.0, 10.0)

            def GetColor(self, value, rgb):
                rgb[:] = [value / 10.0, 0.0, 1.0]

        class Procedural:
            def IsA(self, name):
                return False

            def GetScalarsToColors(self):
                return LookupTableLike()

        tableColors = toolbar.colorNodeRgbFunction(Table())
        self.assertEqual([list(tableColors(t)) for t in (0.0, 0.5, 1.0)], [[0, 0, 0], [0.5, 0, 0], [1.0, 0, 0]])
        procedural = toolbar.colorNodeRgbFunction(Procedural())
        self.assertEqual(list(procedural(0.5)), [0.5, 0.0, 1.0])
        self.assertIsNone(toolbar.colorNodeRgbFunction(None))

    def test_tooltip(self):
        self.assertEqual(toolbar.richToolTip("A<B", "x\ny"), "<b>A&lt;B</b><br>x<br>y")


class _FakeLegend:
    def __init__(self, name):
        self.name, self.attributes, self.views, self.primary = name, {}, [], None
        self.visible, self.title, self.format = False, None, None

    def GetAttribute(self, key):
        return self.attributes.get(key)

    def SetAttribute(self, key, value):
        self.attributes[key] = value

    def GetPrimaryDisplayNode(self):
        return self.primary

    def SetAndObservePrimaryDisplayNode(self, node):
        self.primary = node

    def GetID(self):
        return "legend-" + self.name

    def StartModify(self):
        return 0

    def EndModify(self, previous):
        pass

    def SetOrientation(self, orientation):
        pass

    def SetUseColorNamesForLabels(self, flag):
        pass

    def SetSize(self, width, height):
        pass

    def SetLabelFormat(self, text):
        self.format = text

    def SetTitleText(self, text):
        self.title = text

    def RemoveAllViewNodeIDs(self):
        self.views = []

    def AddViewNodeID(self, viewID):
        self.views.append(viewID)

    def SetVisibility(self, flag):
        self.visible = bool(flag)


class _FakeLegendScene:
    def __init__(self):
        self.legends = []

    def AddNewNodeByClass(self, className, name):
        legend = _FakeLegend(name)
        self.legends.append(legend)
        return legend

    def RemoveNode(self, node):
        self.legends.remove(node)

    def GetSingletonNode(self, name, className):
        return None


class _FakeDisplayable:
    def __init__(self, name, upper=10.0):
        display = mock.MagicMock()
        display.GetID.return_value = name + "-display"
        display.GetWindowLevelMax.return_value = upper
        self.display, self.name, self.legendIDs = display, name, []

    def GetDisplayNode(self):
        return self.display

    def GetName(self):
        return self.name

    def AddAndObserveDisplayNodeID(self, nodeID):
        self.legendIDs.append(nodeID)


@unittest.skipIf("mock" not in globals(), "uses stand-ins for the scene (outside Slicer only)")
class ColorLegendTest(unittest.TestCase):

    def setUp(self):
        self.scene = _FakeLegendScene()
        fakeSlicer = mock.MagicMock()
        fakeSlicer.mrmlScene = self.scene
        fakeSlicer.util.getNodesByClass.side_effect = lambda className: list(self.scene.legends)
        patches = [mock.patch.object(display, "slicer", fakeSlicer),
                   mock.patch.object(display, "colorLegendsEnabled", lambda: self.enabled)]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.enabled = True

    def test_one_legend_per_owner_in_the_given_views(self):
        pet = _FakeDisplayable("PET")
        legend = display.showColorLegend("Epona", pet, display.sliceNodeIDs(["Red", "Green"]), "SUV")
        self.assertEqual(legend.views, ["vtkMRMLSliceNodeRed", "vtkMRMLSliceNodeGreen"])
        self.assertEqual((legend.title, legend.format, legend.visible), ("SUV", "%.1f", True))
        self.assertEqual(pet.legendIDs, [legend.GetID()])
        # Same PET again: the same legend is kept
        self.assertIs(display.showColorLegend("Epona", pet, ["vtkMRMLSliceNodeRed"]), legend)
        self.assertEqual(len(self.scene.legends), 1)
        # Another owner gets its own legend; a new PET replaces the owner's old one
        display.showColorLegend("Compare1", pet, ["a"])
        other = display.showColorLegend("Epona", _FakeDisplayable("PET2", upper=20000.0), ["b"])
        self.assertEqual(len(self.scene.legends), 2)
        self.assertIn(other, self.scene.legends)
        self.assertNotIn(legend, self.scene.legends)
        self.assertEqual(other.format, "%.0f")

    def test_removed_when_turned_off_or_no_volume(self):
        pet = _FakeDisplayable("PET")
        display.showColorLegend("Epona", pet, ["v"])
        self.enabled = False
        self.assertIsNone(display.showColorLegend("Epona", pet, ["v"]))
        self.assertEqual(self.scene.legends, [])
        self.enabled = True
        display.showColorLegend("Epona", pet, ["v"])
        self.assertIsNone(display.showColorLegend("Epona", None, ["v"]))
        self.assertEqual(self.scene.legends, [])


class CustomColorMapTest(unittest.TestCase):

    def test_every_custom_map_has_a_full_table(self):
        for name in display.CUSTOM_COLOR_MAPS:
            rows = display.customColorTable(name)
            self.assertEqual(len(rows), 256, name)
            self.assertTrue(all(len(row) == 3 and all(0.0 <= value <= 1.0 for value in row) for row in rows), name)
            rgbAt = display.customColorRGB(name)
            self.assertEqual(tuple(rgbAt(0.0)), rows[0])
            self.assertEqual(tuple(rgbAt(1.0)), rows[-1])
        self.assertIsNone(display.customColorTable("NoSuchMap"))
        self.assertIsNone(display.customColorRGB("NoSuchMap"))

    def test_fill_color_table(self):
        class Table:
            def __init__(self):
                self.colors, self.range = {}, None
                lookupTable = self

                class _Lut:
                    def SetTableRange(self, low, high):
                        lookupTable.range = (low, high)
                self.lut = _Lut()

            def StartModify(self):
                return 0

            def EndModify(self, previous):
                pass

            def SetTypeToUser(self):
                pass

            def SetNumberOfColors(self, count):
                self.count = count

            def SetColorDefined(self, *args):
                pass

            def SetColor(self, index, name, r, g, b, a):
                self.colors[index] = (r, g, b, a)

            def GetLookupTable(self):
                return self.lut

        table = Table()
        display.fillColorTable(table, [(0.0, 0.0, 0.0), (0.5, 0.25, 1.0)])
        self.assertEqual(table.count, 2)
        self.assertEqual(table.colors[1], (0.5, 0.25, 1.0, 1.0))
        self.assertEqual(table.range, (0, 1))


class ImageKindLabelTest(unittest.TestCase):

    def test_anatomical_modality(self):
        f = values.anatomicalModalityFrom
        self.assertEqual(f("CT", 0.0), "CT")                      # DICOM modality wins
        self.assertEqual(f("MR", -1024.0), "MRI")
        self.assertEqual(f("", -1024.0), "CT")                    # air far below 0 HU
        self.assertEqual(f("", 0.0), "MRI")                       # no negative values: not a CT
        self.assertEqual(f("", -100.0, "abdomen T2 fs"), "MRI")   # unclear values: the name decides
        self.assertEqual(f("", -100.0, "CT 2.5mm"), "CT")
        self.assertIsNone(f("", -100.0, "series 5"))
        self.assertIsNone(f("", None, ""))
        self.assertEqual(f("", float("nan"), "WB_MRI"), "MRI")
        self.assertIsNone(f("", -100.0, "cortex"))                # "ct" inside a word is not a CT

    def test_labels(self):
        self.assertEqual(values.FUNCTIONAL_LABELS.get(None, values.FUNCTIONAL_FALLBACK_LABEL), "SPECT/PET")
        self.assertEqual(values.FUNCTIONAL_LABELS.get("SPECT", values.FUNCTIONAL_FALLBACK_LABEL), "SPECT")
        self.assertEqual(values.ANATOMICAL_LABELS.get(None, values.ANATOMICAL_FALLBACK_LABEL), "CT/MRI")
        self.assertEqual(values.anatomicalLabel(None), "CT/MRI")
        self.assertEqual(values.functionalLabel(None), "SPECT/PET")


class SliceSyncTest(unittest.TestCase):

    def test_only_same_orientation_views_follow(self):
        from types import SimpleNamespace
        from unittest import mock
        axialFusion, axialCt = SimpleNamespace(GetOrientation=lambda: "Axial"), SimpleNamespace(GetOrientation=lambda: "Axial")
        turned = SimpleNamespace(GetOrientation=lambda: "Sagittal")   # an axial view turned with its controller
        copied = []
        with mock.patch.object(display, "copySliceGeometry", lambda source, target: copied.append(target)), \
                mock.patch.object(display, "_sameGeometry", lambda source, target: False), \
                mock.patch.object(display, "repairSliceAspect", lambda node: False):
            sync = display.SliceGeometrySync()
            sync.syncFrom(axialFusion, [axialFusion, axialCt, turned])
        self.assertEqual(copied, [axialCt])
        self.assertFalse(sync._syncing)

    def test_stretched_view_is_corrected(self):
        f = display.correctedFieldOfView
        self.assertIsNone(f((300.0, 150.0, 1.0), (600, 300, 1)))            # matches the view: left alone
        self.assertIsNone(f((300.0, 151.0, 1.0), (600, 300, 1)))            # within 1 %
        self.assertEqual(f((300.0, 300.0, 1.0), (600, 300, 1)), (300.0, 150.0, 1.0))   # stretched: width kept
        self.assertEqual(f((200.0, 100.0, 1.0), (300, 900, 1)), (200.0, 600.0, 1.0))   # tall narrow view
        self.assertIsNone(f((300.0, 300.0, 1.0), (0, 300, 1)))              # no size yet (being laid out)

    def test_sync_recopies_to_a_stretched_target(self):
        from unittest import mock

        class Node:
            def __init__(self, fieldOfView, dimensions):
                self.fieldOfView, self.dimensions = list(fieldOfView), dimensions

            def GetOrientation(self):
                return "Coronal"

            def GetFieldOfView(self):
                return self.fieldOfView

            def SetFieldOfView(self, *fov):
                self.fieldOfView = list(fov)

            def GetDimensions(self):
                return self.dimensions

        source, stretched = Node((300.0, 150.0, 1.0), (600, 300, 1)), Node((300.0, 300.0, 1.0), (600, 300, 1))
        copied = []
        with mock.patch.object(display, "copySliceGeometry", lambda a, b: copied.append(b)):
            # everything else identical: only the stretch differs
            with mock.patch.object(display, "_sameGeometry",
                                   lambda a, b: display.correctedFieldOfView(b.GetFieldOfView(), b.GetDimensions())
                                   is None):
                display.SliceGeometrySync().syncFrom(source, [source, stretched])
        self.assertEqual(copied, [stretched])
        stretchedSource = Node((300.0, 900.0, 1.0), (600, 300, 1))
        with mock.patch.object(display, "copySliceGeometry", lambda a, b: None):
            display.SliceGeometrySync().syncFrom(stretchedSource, [stretchedSource])
        self.assertEqual(stretchedSource.fieldOfView, [300.0, 150.0, 1.0])   # the source itself is repaired

    def test_view_shape_check(self):
        f = display.viewShapeDiffers
        self.assertFalse(f((600, 300, 1), (600, 300)))
        self.assertFalse(f((600, 300, 1), (1200, 600)))           # same shape at another pixel ratio (HiDPI)
        self.assertTrue(f((600, 300, 1), (300, 900)))             # node still has the old shape: stretched
        self.assertFalse(f((300, 300, 1), (900, 300), grid=(3, 1)))   # lightbox: one cell of three
        self.assertFalse(f((0, 300, 1), (300, 900)))              # not laid out yet: leave it to Slicer
        self.assertFalse(f((600, 300, 1), (0, 900)))

    def test_orientation_getter_fallbacks(self):
        from types import SimpleNamespace
        self.assertEqual(display.sliceOrientation(SimpleNamespace(GetOrientationString=lambda: "Coronal")), "Coronal")
        self.assertIsNone(display.sliceOrientation(SimpleNamespace()))


class SecondScreenTest(unittest.TestCase):
    """showOnSecondScreen changes only what is not so already (stand-ins for Qt)."""

    def setUp(self):
        from types import SimpleNamespace
        from unittest import mock

        class Rect:
            def __init__(self, x0, x1):
                self.x0, self.x1 = x0, x1

            def contains(self, point):
                return self.x0 <= point <= self.x1

            def center(self):
                return (self.x0 + self.x1) / 2

        class Window:
            def __init__(self, flags, x, maximized):
                self.flags, self.frameGeometry, self.maximized, self.visible = flags, Rect(x, x + 10), maximized, True
                self.calls = []

            def windowFlags(self):
                return self.flags

            def setWindowFlags(self, flags):
                self.calls.append("flags")
                self.flags = flags

            def setGeometry(self, geometry):
                self.calls.append("geometry")
                self.frameGeometry = Rect(geometry.x0, geometry.x0 + 10)

            def isMaximized(self):
                return self.maximized

            def showMaximized(self):
                self.calls.append("maximize")
                self.maximized = True

            def raise_(self):
                pass

        self.Window, self.Rect = Window, Rect
        screen1, screen2 = SimpleNamespace(geometry=Rect(0, 1000)), SimpleNamespace(geometry=Rect(1001, 2000))
        screen2.availableGeometry = Rect(1001, 2000)
        flagNames = ("Window", "CustomizeWindowHint", "WindowTitleHint", "WindowSystemMenuHint",
                     "WindowMinMaxButtonsHint", "WindowCloseButtonHint")
        fakeQt = SimpleNamespace(Qt=SimpleNamespace(**{name: 1 << i for i, name in enumerate(flagNames)}),
                                 QGuiApplication=SimpleNamespace(screens=lambda: [screen1, screen2]))
        self.allFlags = (1 << len(flagNames)) - 1
        fakeSlicer = SimpleNamespace(util=SimpleNamespace(
            mainWindow=lambda: SimpleNamespace(frameGeometry=Rect(100, 200))))
        self.patches = [mock.patch.object(layouts, "qt", fakeQt), mock.patch.object(layouts, "slicer", fakeSlicer)]
        for patch in self.patches:
            patch.start()

    def tearDown(self):
        for patch in self.patches:
            patch.stop()

    def test_new_window_is_set_up(self):
        window = self.Window(flags=1, x=300, maximized=False)        # a fresh floating dock on screen 1
        layouts.showOnSecondScreen(window)
        self.assertEqual(window.calls, ["flags", "geometry", "maximize"])

    def test_window_already_right_is_left_alone(self):
        """Switching between the two dual monitor layouts: the window is kept, nothing may be re-applied."""
        window = self.Window(flags=self.allFlags, x=1500, maximized=True)
        layouts.showOnSecondScreen(window)
        self.assertEqual(window.calls, [])

    def test_flags_check(self):
        self.assertTrue(layouts.hasAllFlags(7, 5))
        self.assertFalse(layouts.hasAllFlags(4, 5))
        self.assertFalse(layouts.hasAllFlags(None, 5))



class MipTransferFunctionTest(unittest.TestCase):
    """MIP color points: white at lower, black at upper, carried out to the data minimum / maximum."""

    def test_window_inside_data(self):
        points = display.mipColorPoints(0.0, 10.0, (-2.0, 42.0))
        self.assertEqual(points, [(-2.0, 1.0), (0.0, 1.0), (10.0, 0.0), (42.0, 0.0)])
        self.assertEqual(display.greyRangeFromPoints(points), (0.0, 10.0))

    def test_no_data_range_or_close_ends(self):
        self.assertEqual(display.mipColorPoints(0.0, 10.0), [(0.0, 1.0), (10.0, 0.0)])
        # Data max barely above the window: no extra point (tiny GPU table), clamping keeps it black
        self.assertEqual(display.mipColorPoints(0.0, 10.0, (0.0, 10.2)), [(0.0, 1.0), (10.0, 0.0)])
        self.assertEqual(display.mipColorPoints(0.0, 100.0, (0.0, 80.0)), [(0.0, 1.0), (100.0, 0.0)])

    def test_degenerate_window(self):
        points = display.mipColorPoints(5.0, 5.0, (0.0, 10.0))
        self.assertEqual((points[0], points[1], points[-1]), ((0.0, 1.0), (5.0, 1.0), (10.0, 0.0)))
        self.assertTrue(points[2][0] > 5.0 and points[2][1] == 0.0)

    def test_grey_range_of_old_or_foreign_functions(self):
        self.assertEqual(display.greyRangeFromPoints([(0.0, 1.0), (7.0, 0.0)]), (0.0, 7.0))   # older scenes
        self.assertIsNone(display.greyRangeFromPoints([(0.0, 0.0), (7.0, 1.0)]))           # not a MIP ramp

    def test_transfer_functions_on_a_fake_property(self):
        class Function:
            def __init__(self):
                self.points, self.clamping = [], 0

            def RemoveAllPoints(self):
                self.points = []

            def AddRGBPoint(self, x, r, g, b):
                self.points.append((x, r, g, b, 0.5, 0.0))

            def AddPoint(self, x, y):
                self.points.append((x, y))

            def SetClamping(self, value):
                self.clamping = value

            def GetSize(self):
                return len(self.points)

            def GetNodeValue(self, index, node):
                node[:] = list(self.points[index])

        color, opacity = Function(), Function()
        image = type("Image", (), {"GetNumberOfPoints": lambda self: 10, "GetScalarRange": lambda self: (0.0, 60.0)})()
        volumeProperty = type("VP", (), {"GetRGBTransferFunction": lambda self, i: color})()
        propertyNode = type("PN", (), {"GetVolumeProperty": lambda self: volumeProperty,
                                       "GetScalarOpacity": lambda self: opacity, "Modified": lambda self: None})()
        volume = type("V", (), {"GetImageData": lambda self: image})()
        vrNode = type("VR", (), {"GetVolumePropertyNode": lambda self: propertyNode,
                                 "GetVolumeNode": lambda self: volume, "Modified": lambda self: None})()
        self.assertTrue(display.setMipTransferFunctions(vrNode, 0.0, 10.0))
        self.assertEqual([p[0] for p in color.points], [0.0, 10.0, 60.0])
        self.assertEqual(color.points[-1][1:4], (0.0, 0.0, 0.0))     # hottest voxel: black
        self.assertEqual(opacity.points, [(0.0, 1.0), (60.0, 1.0)])
        self.assertEqual((color.clamping, opacity.clamping), (1, 1))
        self.assertEqual(display.mipGreyRange(vrNode), (0.0, 10.0))


class RulerToolTest(unittest.TestCase):
    """The distance ruler with a fake scene: one line per click, unfinished lines dropped, never an ROI node."""

    def setUp(self):
        from types import SimpleNamespace
        from unittest import mock
        test = self

        class Interaction:
            Place, ViewTransform = 1, 2

            def __init__(self):
                self.mode, self.observers = self.ViewTransform, {}

            def AddObserver(self, event, callback):
                tag = len(self.observers) + 1
                self.observers[tag] = callback
                return tag

            def RemoveObserver(self, tag):
                self.observers.pop(tag, None)

            def _modified(self):
                for callback in list(self.observers.values()):
                    callback(self, "ModifiedEvent")

            def SetPlaceModePersistence(self, value):
                self._modified()

            def GetCurrentInteractionMode(self):
                return self.mode

            def SetCurrentInteractionMode(self, mode):
                self.mode = mode
                self._modified()

            def SwitchToViewTransformMode(self):
                self.SetCurrentInteractionMode(self.ViewTransform)

        class Selection:
            activeID = None

            def SetReferenceActivePlaceNodeClassName(self, name):
                pass

            def SetActivePlaceNodeID(self, nodeID):
                self.activeID = nodeID

            def GetActivePlaceNodeID(self):
                return self.activeID

        class Line(_FakeNode):
            def __init__(self, name, nodeID):
                super().__init__()
                self.name, self.nodeID, self.points, self.scene = name, nodeID, [], test.scene

            def GetName(self):
                return self.name

            def GetID(self):
                return self.nodeID

            def GetScene(self):
                return self.scene

            def GetDisplayNode(self):
                return SimpleNamespace(SetSelectedColor=lambda *a: None)

            def GetNumberOfDefinedControlPoints(self):
                return len(self.points)

            def GetNumberOfControlPoints(self):
                return len(self.points)

            def GetNthControlPointPositionWorld(self, index, out):
                out[:] = self.points[index]

        class Scene:
            def __init__(self):
                self.nodes = []

            def AddNewNodeByClass(self, className, name):
                node = Line(name, f"vtkMRMLMarkupsLineNode{len(self.nodes) + 1}")
                self.nodes.append(node)
                return node

            def RemoveNode(self, node):
                self.nodes.remove(node)
                node.scene = None

        self.scene, self.interaction, self.selection = Scene(), Interaction(), Selection()
        fakeSlicer = SimpleNamespace(
            mrmlScene=self.scene,
            app=SimpleNamespace(applicationLogic=lambda: SimpleNamespace(
                GetInteractionNode=lambda: self.interaction, GetSelectionNode=lambda: self.selection)),
            util=SimpleNamespace(getNodesByClass=lambda className: list(self.scene.nodes),
                                 showStatusMessage=lambda *a: None))
        self.patches = [mock.patch.object(measure, "slicer", fakeSlicer),
                        mock.patch.object(measure, "vtk", SimpleNamespace(vtkCommand=SimpleNamespace(ModifiedEvent=33)))]
        for patch in self.patches:
            patch.start()
        self.states = []
        self.ruler = measure.RulerTool(self.states.append)

    def tearDown(self):
        for patch in self.patches:
            patch.stop()

    def test_line_kept_when_finished(self):
        node = self.ruler.start()
        self.assertTrue(measure.isRulerNode(node) and node.GetName() == "Ruler 1")
        self.assertEqual(self.interaction.mode, self.interaction.Place)
        self.assertEqual(self.selection.activeID, node.GetID())
        node.points = [[0.0, 0.0, 0.0], [30.0, 40.0, 0.0]]
        self.interaction.SwitchToViewTransformMode()          # Slicer ends single place mode after the 2nd point
        self.assertEqual(self.scene.nodes, [node])
        self.assertEqual(self.states, [True, False])
        self.assertEqual(measure.RulerTool._lengthText(node), "50.0 mm")
        self.assertIsNone(node.GetAttribute(roiset.ROI_SET_ATTRIBUTE))   # never an ROI set node
        self.assertEqual(self.ruler.start().GetName(), "Ruler 2")

    def test_cancelled_line_removed(self):
        node = self.ruler.start()
        node.points = [[0.0, 0.0, 0.0]]
        self.interaction.SwitchToViewTransformMode()          # Escape after one point
        self.assertEqual(self.scene.nodes, [])
        self.assertFalse(self.ruler.placing)
        self.ruler.start()
        self.ruler.setPlacing(False)                          # button released
        self.assertEqual(self.scene.nodes, [])
        self.assertEqual(self.interaction.mode, self.interaction.ViewTransform)
        self.assertEqual(self.interaction.observers, {})

    def test_other_place_mode_ends_ruler(self):
        self.ruler.start()
        self.selection.SetActivePlaceNodeID("ROI points")    # e.g. Place ROI
        self.interaction.SetCurrentInteractionMode(self.interaction.Place)
        self.assertEqual(self.scene.nodes, [])
        self.assertFalse(self.ruler.placing)

    def test_delete_all(self):
        first = self.ruler.start()
        first.points = [[0.0, 0.0, 0.0], [1.0, 0.0, 0.0]]
        self.interaction.SwitchToViewTransformMode()
        self.ruler.start()
        self.ruler.deleteAll()
        self.assertEqual(self.scene.nodes, [])


class RoiKeyTest(unittest.TestCase):
    """The user-selectable ROI key: validation, and both modules' handlers following a change."""

    def test_first_key_combination(self):
        self.assertEqual(shortcuts.firstKeyCombination("Ctrl+R, I"), "Ctrl+R")
        self.assertEqual(shortcuts.firstKeyCombination(" F2 "), "F2")
        self.assertEqual(shortcuts.firstKeyCombination(","), ",")
        self.assertEqual(shortcuts.firstKeyCombination(None), "")

    def test_display_key(self):
        self.assertEqual(shortcuts.displayKey("Ins"), "Insert")
        self.assertEqual(shortcuts.displayKey("Ctrl+Ins"), "Ctrl+Insert")
        self.assertEqual(shortcuts.displayKey("F2"), "F2")
        self.assertEqual(shortcuts.displayKey("+"), "+")

    @unittest.skipUnless(_STAND_INS, "uses stand-ins for Qt / Slicer (inside Slicer it would change real settings)")
    def test_insert_and_ins_are_one_key(self):
        """Qt writes Insert as "Ins": resetting to Insert while Insert is in use must not be refused."""
        registry, state = {}, {"key": None, "handlers": {}, "listeners": {}}
        qtNames = {"Insert": "Ins", "Ins": "Ins", "Key_F5": "F5"}   # what QKeySequence(...).toString() gives
        with mock.patch.object(shortcuts, "_registry", return_value=registry), \
                mock.patch.object(shortcuts, "_roiState", return_value=state), \
                mock.patch.object(shortcuts, "keyText", side_effect=lambda key: qtNames.get(key, str(key))), \
                mock.patch.object(shortcuts.qt.QSettings(), "value", return_value=None):
            shortcuts.registerShortcut("Easy_fusion", "Key_F5", print)
            shortcuts.registerRoiShortcut("Easy_fusion", print)
            self.assertEqual(shortcuts.roiKey(), "Ins")
            self.assertEqual(shortcuts.roiKeyLabel(), "Insert")
            with mock.patch.object(shortcuts.slicer.util.mainWindow(), "findChildren", return_value=[]):
                self.assertIsNone(shortcuts.resetRoiKey())
                self.assertIsNone(shortcuts.setRoiKey("Insert"))
                self.assertIn("already used", shortcuts.setRoiKey("Key_F5"))
                self.assertIsNone(shortcuts.setRoiKey("F2"))
            self.assertEqual(set(registry), {"Key_F5", "F2"})

    def test_check_roi_key(self):
        used = {"F5": "the Epona modules (window presets)", "Ctrl+S": "Slicer ('Save')"}
        self.assertIsNone(shortcuts.checkRoiKey("F2", used))
        self.assertIsNone(shortcuts.checkRoiKey("Ctrl+R", used))
        self.assertIn("already used", shortcuts.checkRoiKey("F5", used))
        self.assertIn("Save", shortcuts.checkRoiKey("Ctrl+S", used))
        for key in ("Esc", "Up", "Del", "Space", "Ctrl+Shift"):
            self.assertIsNotNone(shortcuts.checkRoiKey(key, used), key)
        self.assertIsNotNone(shortcuts.checkRoiKey("", used))

    @unittest.skipUnless(_STAND_INS, "uses stand-ins for Qt / Slicer (inside Slicer it would change real settings)")
    def test_set_roi_key_moves_handlers(self):
        registry, state = {}, {"key": "Insert", "handlers": {}, "listeners": {}}
        seen = []
        with mock.patch.object(shortcuts, "_registry", return_value=registry), \
                mock.patch.object(shortcuts, "_roiState", return_value=state), \
                mock.patch.object(shortcuts, "keyText", side_effect=lambda key: str(key)), \
                mock.patch.object(shortcuts, "usedKeys", return_value={"F5": "window presets"}):
            shortcuts.registerRoiShortcut("Easy_fusion", print, onKeyChanged=seen.append)
            shortcuts.registerRoiShortcut("EponaCompare", repr, predicate=lambda: True)
            self.assertEqual(set(registry["Insert"]["handlers"]), {"Easy_fusion", "EponaCompare"})
            self.assertIn("already used", shortcuts.setRoiKey("F5"))
            self.assertIn("Insert", registry)
            self.assertIsNone(shortcuts.setRoiKey("F2"))
            self.assertNotIn("Insert", registry)
            self.assertEqual(set(registry["F2"]["handlers"]), {"Easy_fusion", "EponaCompare"})
            self.assertEqual(shortcuts.roiKey(), "F2")
            self.assertEqual(seen, ["F2"])
            shortcuts.unregisterShortcuts("Easy_fusion")
            self.assertEqual(set(registry["F2"]["handlers"]), {"EponaCompare"})
            self.assertEqual(state["listeners"], {})


class _FakeInteractor:
    def __init__(self):
        self.y = 0
        self.shift = self.ctrl = self.alt = 0
        self.aborted = []

    def GetEventPosition(self):
        return (10, self.y)

    def GetShiftKey(self):
        return self.shift

    def GetControlKey(self):
        return self.ctrl

    def GetAltKey(self):
        return self.alt


class LeftDragSliceScrollTest(unittest.TestCase):
    """Left drag up / down browses slices, unless placing, on a markup, or with a modifier key."""

    def test_slices_for_drag(self):
        self.assertEqual(slicescroll.slicesForDrag(9, 4), (2, 1))
        self.assertEqual(slicescroll.slicesForDrag(-9, 4), (-2, -1))
        self.assertEqual(slicescroll.slicesForDrag(3, 4), (0, 3))
        self.assertEqual(slicescroll.slicesForDrag(5, 0), (0, 5))

    def test_clamp_offset(self):
        self.assertEqual(slicescroll.clampOffset(12.0, -10.0, 10.0), 10.0)
        self.assertEqual(slicescroll.clampOffset(-12.0, -10.0, 10.0), -10.0)
        self.assertEqual(slicescroll.clampOffset(3.0, None, None), 3.0)
        self.assertEqual(slicescroll.clampOffset(3.0, 1.0, -1.0), 3.0)   # no volume: empty range

    def _drag(self, interactor, moves, placing=False, onMarkup=False, selected="Easy_fusion"):
        scroll = slicescroll.LeftDragSliceScroll()
        scroll.owners.add("Easy_fusion")
        scroll.installed["Red"] = (interactor, [1, 2, 3])
        scroll._abort = lambda name, caller, index: caller.aborted.append(index)
        steps = []
        layoutManager = mock.MagicMock()
        with mock.patch.object(slicescroll, "placeModeActive", return_value=placing), \
                mock.patch.object(slicescroll, "markupUnderMouse", return_value=onMarkup), \
                mock.patch.object(slicescroll, "scrollSlices", side_effect=lambda widget, n: steps.append(n)), \
                mock.patch.object(slicescroll.slicer.app, "layoutManager", return_value=layoutManager), \
                mock.patch.object(slicescroll, "selectedModuleName", return_value=selected), \
                mock.patch.object(slicescroll, "leftDragScrollEnabled", return_value=True):
            scroll._onPress("Red", interactor)
            for y in moves:
                interactor.y = y
                scroll._onMove("Red", interactor)
            scroll._onRelease("Red", interactor)
        return steps

    @unittest.skipUnless(_STAND_INS, "uses stand-ins for Qt / Slicer (inside Slicer it would change real settings)")
    def test_drag_scrolls(self):
        interactor = _FakeInteractor()
        self.assertEqual(self._drag(interactor, [3, 9, -3]), [2, -2])   # up 9 px = 2 slices (1 px left), down 12
        self.assertEqual(interactor.aborted, [0, 1, 1, 1, 2])          # Slicer's window / level never starts

    @unittest.skipUnless(_STAND_INS, "uses stand-ins for Qt / Slicer (inside Slicer it would change real settings)")
    def test_left_to_slicer(self):
        for kwargs in ({"placing": True}, {"onMarkup": True}):
            interactor = _FakeInteractor()
            self.assertEqual(self._drag(interactor, [20], **kwargs), [], kwargs)
            self.assertEqual(interactor.aborted, [])
        interactor = _FakeInteractor()
        interactor.ctrl = 1
        self.assertEqual(self._drag(interactor, [20]), [])
        self.assertEqual(interactor.aborted, [])

    @unittest.skipUnless(_STAND_INS, "uses stand-ins for Qt / Slicer (inside Slicer it would change real settings)")
    def test_other_module_keeps_slicer_mouse(self):
        """Segment Editor (or any other module) shown: the left button is never taken, even if exit() was missed."""
        interactor = _FakeInteractor()
        self.assertEqual(self._drag(interactor, [20], selected="SegmentEditor"), [])
        self.assertEqual(interactor.aborted, [])


class MipPickTest(unittest.TestCase):
    """ROI on the MIP: hottest voxel along the line of sight; clicks while placing go to the module."""

    def test_clip_line_to_box(self):
        t = mippick.clipLineToBox([-10, 1, 1], [10, 1, 1], [0, 0, 0], [4, 4, 4])
        self.assertAlmostEqual(t[0], 0.5)
        self.assertAlmostEqual(t[1], 0.7)
        self.assertIsNone(mippick.clipLineToBox([-10, 9, 1], [10, 9, 1], [0, 0, 0], [4, 4, 4]))
        self.assertIsNone(mippick.clipLineToBox([1, 9, 1], [1, 9, 1.5], [0, 0, 0], [4, 4, 4]))

    def test_brightest_voxel_on_axis_ray(self):
        array = np.zeros((5, 6, 7))       # [k, j, i]
        array[3, 2, 4] = 9.0              # on the ray (i = 4, j = 2)
        array[1, 2, 1] = 20.0             # hotter, but not on the ray
        array[0, 2, 4] = 5.0
        # ray along k from far outside the volume, both directions (the line is infinite)
        self.assertEqual(mippick.brightestVoxelOnLine(array, [4, 2, -100], [4, 2, -99]), (4, 2, 3))
        self.assertEqual(mippick.brightestVoxelOnLine(array, [4, 2, 100], [4, 2, 99]), (4, 2, 3))
        # half-voxel offsets round to the voxel the ray passes through
        self.assertEqual(mippick.brightestVoxelOnLine(array, [4.3, 1.8, 0], [4.3, 1.8, 1]), (4, 2, 3))

    def test_brightest_voxel_oblique_and_ties(self):
        array = np.zeros((10, 10, 10))
        for n in range(10):
            array[n, n, n] = 1.0
        array[7, 7, 7] = 3.0
        self.assertEqual(mippick.brightestVoxelOnLine(array, [0, 0, 0], [1, 1, 1]), (7, 7, 7))
        array[7, 7, 7] = 1.0              # all equal: the voxel nearest the viewer (start side)
        self.assertEqual(mippick.brightestVoxelOnLine(array, [12, 12, 12], [11, 11, 11]), (9, 9, 9))

    def test_brightest_voxel_misses(self):
        array = np.ones((4, 4, 4))
        self.assertIsNone(mippick.brightestVoxelOnLine(array, [10, 10, 0], [10, 10, 1]))
        self.assertIsNone(mippick.brightestVoxelOnLine(np.full((2, 2, 2), np.nan), [0, 0, 0], [0, 0, 1]))
        self.assertIsNone(mippick.brightestVoxelOnLine(np.ones((4, 4)), [0, 0, 0], [0, 0, 1]))
        array[2, 1, 1] = np.nan           # NaN voxels are skipped, not taken as the maximum
        array[3, 1, 1] = 2.0
        self.assertEqual(mippick.brightestVoxelOnLine(array, [1, 1, 0], [1, 1, 1]), (1, 1, 3))

    def test_point_outside_view(self):
        self.assertFalse(mippick.pointOutsideView([10, 10, 0, 1], 100, 50))
        self.assertTrue(mippick.pointOutsideView([-1, 10, 0, 1], 100, 50))
        self.assertTrue(mippick.pointOutsideView([10, 51, 0, 1], 100, 50))

    def _click(self, handlers, placing=True):
        placer = mippick.MipClickPlacer()
        placer.handlers = dict(handlers)
        interactor = _FakeInteractor()
        interactor.y = 33
        placer.installed["vtkMRMLViewNode1"] = (interactor, [1, 2])
        placer._abort = lambda key, caller, index: caller.aborted.append(index)
        placer._widget = lambda key: "widget"
        with mock.patch.object(mippick, "placeModeActive", return_value=placing):
            placer._onPress("vtkMRMLViewNode1", interactor)
            placer._onRelease("vtkMRMLViewNode1", interactor)
        return interactor

    @unittest.skipUnless(_STAND_INS, "uses stand-ins for Qt / Slicer")
    def test_click_handed_to_module(self):
        calls = []
        interactor = self._click({"A": lambda w, x, y: calls.append(("A", w, x, y)) or False,
                                  "B": lambda w, x, y: calls.append(("B", w, x, y)) or True})
        self.assertEqual(calls, [("A", "widget", 10, 33), ("B", "widget", 10, 33)])
        self.assertEqual(interactor.aborted, [0, 1])   # Slicer does not place a point of its own

    @unittest.skipUnless(_STAND_INS, "uses stand-ins for Qt / Slicer")
    def test_click_left_to_slicer(self):
        calls = []
        interactor = self._click({"A": lambda w, x, y: calls.append("A") or False})
        self.assertEqual(interactor.aborted, [])        # no module placed: rotate / Slicer's own placing
        interactor = self._click({"A": lambda w, x, y: calls.append("A") or True}, placing=False)
        self.assertEqual(interactor.aborted, [])        # not placing: the MIP rotates as usual
        self.assertEqual(calls, ["A"])


if __name__ == "__main__":
    unittest.main()
