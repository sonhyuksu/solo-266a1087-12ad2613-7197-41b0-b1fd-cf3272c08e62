"""Flask 端到端测试：上传、失败保留结果、排除影像联动。"""

import io
import sys
import unittest

sys.path.insert(0, ".")

from app.app import app  # noqa: E402

HEADER = "片号,优先级,xmin,ymin,xmax,ymax,判读结果\n"
PRE_CSV = HEADER + "PA,5,0,0,100,100,干地\n"
POST_CSV = (
    HEADER
    + "QA,5,0,0,60,100,干地\n"
    + "QB,5,60,0,100,100,积水\n"
)


class AppFlowTests(unittest.TestCase):
    def setUp(self):
        app.config["TESTING"] = True
        self.client = app.test_client()

    def _post_csv(self, period, content):
        data = {"file": (io.BytesIO(content.encode("utf-8")), f"{period}.csv")}
        return self.client.post(
            f"/api/upload/{period}", data=data, content_type="multipart/form-data"
        )

    def test_full_flow_and_matrix(self):
        resp = self.client.post("/api/bbox", json={
            "xmin": 0, "ymin": 0, "xmax": 100, "ymax": 100,
        })
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["ok"], True)

        r1 = self._post_csv("pre", PRE_CSV)
        self.assertEqual(r1.status_code, 200)
        r2 = self._post_csv("post", POST_CSV)
        self.assertEqual(r2.status_code, 200)

        state = self.client.get("/api/state").get_json()
        result = state["result"]
        self.assertIsNotNone(result)
        # 灾前全干地；灾后西 60% 干、东 40% 积水
        self.assertEqual(result["matrix"][1][0]["area"], 4000)  # 干地->积水
        self.assertEqual(result["matrix"][1][1]["area"], 6000)  # 干地->干地
        self.assertTrue(result["matrix"][1][0]["is_new_water"])

    def test_failed_upload_keeps_current_result(self):
        self.client.post("/api/bbox", json={
            "xmin": 0, "ymin": 0, "xmax": 100, "ymax": 100,
        })
        self._post_csv("pre", PRE_CSV)
        self._post_csv("post", POST_CSV)
        before = self.client.get("/api/state").get_json()["result"]
        self.assertEqual(before["matrix"][1][0]["area"], 4000)

        # 损坏的灾后 CSV：应失败且不动状态
        bad = self._post_csv("post", "片号,优先级\n只有,两列\n")
        self.assertEqual(bad.status_code, 400)
        payload = bad.get_json()
        self.assertFalse(payload["ok"])
        self.assertIn("当前结果已保留", payload["error"])

        after = self.client.get("/api/state").get_json()
        self.assertEqual(after["filenames"]["post"], "post.csv")
        self.assertEqual(after["result"]["matrix"][1][0]["area"], 4000)

        # 未带文件同样保留
        no_file = self.client.post("/api/upload/pre", data={})
        self.assertEqual(no_file.status_code, 400)
        still = self.client.get("/api/state").get_json()
        self.assertTrue(still["uploaded"]["pre"])

    def test_exclusion_updates_area_and_detail(self):
        self.client.post("/api/bbox", json={
            "xmin": 0, "ymin": 0, "xmax": 100, "ymax": 100,
        })
        # 灾前：低优先级积水全覆盖 + 高优先级干地全覆盖
        pre = (
            HEADER
            + "LOW,1,0,0,100,100,积水\n"
            + "HIGH,5,0,0,100,100,干地\n"
        )
        self._post_csv("pre", pre)
        self._post_csv("post", "".join([HEADER, "P,5,0,0,100,100,积水\n"]))

        state = self.client.get("/api/state").get_json()
        # 高优先级干地生效：干地->积水 10000
        self.assertEqual(state["result"]["matrix"][1][0]["area"], 10000)

        resp = self.client.post("/api/exclusions", json={"pre": ["HIGH"], "post": []})
        self.assertEqual(resp.status_code, 200)
        updated = resp.get_json()["state"]["result"]
        # HIGH 被排除：LOW 积水生效 -> 积水->积水 10000；干地->积水归零
        self.assertEqual(updated["matrix"][0][0]["area"], 10000)
        self.assertEqual(updated["matrix"][1][0]["area"], 0)
        blocks = updated["blocks_by_cell"]["1-1"]
        self.assertTrue(all(b["pre_frames"] == ["LOW"] for b in blocks))
        self.assertEqual(updated["periods"]["pre"]["excluded_frames"], ["HIGH"])

        # 排除不存在的片号 -> 400
        bad = self.client.post("/api/exclusions", json={"pre": ["GHOST"], "post": []})
        self.assertEqual(bad.status_code, 400)

        # 恢复勾选（清空排除）
        back = self.client.post("/api/exclusions", json={"pre": [], "post": []})
        self.assertEqual(back.get_json()["state"]["result"]["matrix"][1][0]["area"], 10000)

    def test_bbox_validation_preserves_old_bbox(self):
        self.client.post("/api/bbox", json={
            "xmin": 0, "ymin": 0, "xmax": 100, "ymax": 100,
        })
        bad = self.client.post("/api/bbox", json={
            "xmin": 0, "ymin": 0, "xmax": "abc", "ymax": 100,
        })
        self.assertEqual(bad.status_code, 400)
        state = self.client.get("/api/state").get_json()
        self.assertEqual(state["bbox"], [0, 0, 100, 100])

    def test_sample_download_and_index(self):
        page = self.client.get("/")
        self.assertEqual(page.status_code, 200)
        sample = self.client.get("/api/sample/pre")
        self.assertEqual(sample.status_code, 200)
        self.assertIn("text/csv", sample.headers["Content-Type"])
        self.assertIn("片号", sample.data.decode("utf-8"))


class ConnectivityFlowTests(unittest.TestCase):
    def setUp(self):
        app.config["TESTING"] = True
        self.client = app.test_client()
        self.client.post("/api/bbox", json={
            "xmin": 0, "ymin": 0, "xmax": 100, "ymax": 100,
        })
        self._post_csv("pre", HEADER + "PRE,5,0,0,100,100,干地\n")
        self._post_csv("post", HEADER
                       + "L,5,0,0,40,100,积水\n"
                       + "R,5,60,0,100,100,积水\n")

    def _post_csv(self, period, content):
        data = {"file": (io.BytesIO(content.encode("utf-8")), f"{period}.csv")}
        return self.client.post(
            f"/api/upload/{period}", data=data, content_type="multipart/form-data"
        )

    def _points(self, a, b):
        return self.client.post("/api/points", json={"a": a, "b": b})

    def test_points_and_pending_then_measured(self):
        resp = self._points({"x": 20, "y": 50}, {"x": 80, "y": 50})
        self.assertEqual(resp.status_code, 200)
        conn = resp.get_json()["state"]["connectivity"]
        self.assertEqual(conn["verdict"], "pending")
        self.assertTrue(conn["has_necessary_group"])
        self.assertEqual(len(conn["must_cut_groups"]), 1)

        # 实测中段为积水 -> 已证实
        m = self.client.post("/api/measured", json={
            "xmin": 40, "ymin": 0, "xmax": 60, "ymax": 100, "kind": "water",
        })
        self.assertEqual(m.status_code, 200)
        state = m.get_json()["state"]
        self.assertEqual(state["connectivity"]["verdict"], "connected")
        self.assertEqual(state["measured"]["kind"], "water")

        # 清除实测 -> 回到待核
        cleared = self.client.post("/api/measured", json={"clear": True})
        self.assertIsNone(cleared.get_json()["state"]["measured"])
        self.assertEqual(cleared.get_json()["state"]["connectivity"]["verdict"], "pending")

    def test_measured_must_be_inside_bbox(self):
        bad = self.client.post("/api/measured", json={
            "xmin": -10, "ymin": 0, "xmax": 10, "ymax": 10, "kind": "dry",
        })
        self.assertEqual(bad.status_code, 400)
        self.assertIn("核查范围内", bad.get_json()["error"])

    def test_measured_kept_on_new_upload_and_recomputed(self):
        self._points({"x": 20, "y": 50}, {"x": 80, "y": 50})
        self.client.post("/api/measured", json={
            "xmin": 40, "ymin": 0, "xmax": 60, "ymax": 100, "kind": "water",
        })
        state = self.client.get("/api/state").get_json()
        self.assertEqual(state["connectivity"]["verdict"], "connected")
        # 换交影像后实测保留，结论按新判读重算
        self._post_csv("post", HEADER + "ALL,5,0,0,100,100,积水\n")
        state2 = self.client.get("/api/state").get_json()
        self.assertIsNotNone(state2["measured"])
        self.assertEqual(state2["connectivity"]["verdict"], "connected")
        # 新影像把选点 A 判为干地 -> 撤下结论并指出 A
        self._post_csv("post", HEADER
                       + "L,5,0,0,40,100,干地\n"
                       + "R,5,40,0,100,100,积水\n")
        conn = self.client.get("/api/state").get_json()["connectivity"]
        self.assertTrue(conn["withdrawn"])
        self.assertIn("选点A", conn["summary"])

    def test_point_out_of_range_withdraws_verdict(self):
        self._points({"x": 20, "y": 50}, {"x": 80, "y": 50})
        self.client.post("/api/measured", json={
            "xmin": 40, "ymin": 0, "xmax": 60, "ymax": 100, "kind": "water",
        })
        self.assertEqual(
            self.client.get("/api/state").get_json()["connectivity"]["verdict"],
            "connected",
        )
        # 缩小核查范围，B 落在范围外 -> 撤下结论并指出该点
        self.client.post("/api/bbox", json={
            "xmin": 0, "ymin": 0, "xmax": 50, "ymax": 100,
        })
        conn = self.client.get("/api/state").get_json()["connectivity"]
        self.assertTrue(conn["withdrawn"])
        self.assertIn("选点B", conn["summary"])
        self.assertNotEqual(conn["verdict"], "connected")

    def test_point_validation_and_clear(self):
        bad = self._points({"x": "a", "y": 1}, {"x": 80, "y": 50})
        self.assertEqual(bad.status_code, 400)
        half = self._points({"x": 1}, None)
        self.assertEqual(half.status_code, 400)
        ok = self._points({"x": 20, "y": 50}, {"x": 80, "y": 50})
        self.assertEqual(ok.get_json()["state"]["points"]["a"], [20, 50])
        cleared = self._points(None, None)
        self.assertEqual(cleared.get_json()["state"]["points"], {"a": None, "b": None})

    def test_exclusion_recomputes_connectivity(self):
        # 灾前低优先级积水 + 高优先级干地；灾后中段积水
        self.client.post("/api/upload/pre", data={
            "file": (io.BytesIO((
                HEADER + "LOW,1,0,0,100,100,积水\nHIGH,5,0,0,100,100,干地\n"
            ).encode()), "pre.csv"),
        }, content_type="multipart/form-data")
        self._post_csv("post", HEADER + "ALL,5,0,0,100,100,积水\n")
        self._points({"x": 20, "y": 50}, {"x": 80, "y": 50})
        self.assertEqual(
            self.client.get("/api/state").get_json()["connectivity"]["verdict"],
            "connected",
        )
        # 排除灾前 HIGH：灾前变积水，灾后仍积水 -> 结论保持已证实
        resp = self.client.post("/api/exclusions", json={"pre": ["HIGH"], "post": []})
        self.assertEqual(resp.get_json()["state"]["connectivity"]["verdict"], "connected")


if __name__ == "__main__":
    unittest.main(verbosity=2)
