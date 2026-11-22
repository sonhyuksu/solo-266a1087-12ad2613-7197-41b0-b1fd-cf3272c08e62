"""核心算法单元测试（标准库 unittest，无第三方依赖）。"""

import sys
import unittest

sys.path.insert(0, ".")

from app.logic import (  # noqa: E402
    CSVParseError,
    CONFLICT,
    DRY,
    MISSING,
    WATER,
    Record,
    build_survey,
    check_connectivity,
    compute,
    make_measured_rect,
    parse_csv,
)


def r(frame, pri, x0, y0, x1, y1, result):
    return Record(frame=frame, priority=pri, xmin=x0, ymin=y0,
                  xmax=x1, ymax=y1, result=result)


def cell(result_obj, pre, post):
    return result_obj["matrix"][pre - 1][post - 1]


class ComputeTests(unittest.TestCase):
    def test_basic_dry_to_water_area(self):
        bbox = (0, 0, 100, 100)
        records = {
            "pre": [r("PA", 5, 0, 0, 100, 100, DRY)],
            "post": [
                r("QA", 5, 0, 0, 60, 100, DRY),
                r("QB", 5, 60, 0, 100, 100, WATER),
            ],
        }
        out = compute(records, bbox)
        self.assertEqual(cell(out, DRY, DRY)["area"], 6000)
        self.assertEqual(cell(out, DRY, WATER)["area"], 4000)
        self.assertTrue(cell(out, DRY, WATER)["is_new_water"])
        self.assertFalse(cell(out, DRY, DRY)["is_new_water"])
        # 每处只计一次：矩阵总面积等于核查范围面积
        total = sum(c["area"] for row in out["matrix"] for c in row)
        self.assertEqual(total, 10000)
        # 下钻明细的坐标与片号
        blocks = out["blocks_by_cell"][f"{DRY}-{WATER}"]
        self.assertEqual(len(blocks), 1)
        self.assertEqual(
            (blocks[0]["xmin"], blocks[0]["ymin"], blocks[0]["xmax"], blocks[0]["ymax"]),
            (60, 0, 100, 100),
        )
        self.assertEqual(blocks[0]["post_frames"], ["QB"])
        self.assertEqual(blocks[0]["pre_frames"], ["PA"])

    def test_highest_priority_wins(self):
        bbox = (0, 0, 100, 100)
        records = {
            "pre": [
                r("low", 1, 0, 0, 100, 100, WATER),
                r("high", 5, 0, 0, 50, 100, DRY),
            ],
            "post": [r("p", 5, 0, 0, 100, 100, DRY)],
        }
        out = compute(records, bbox)
        self.assertEqual(cell(out, DRY, DRY)["area"], 5000)
        self.assertEqual(cell(out, WATER, DRY)["area"], 5000)
        # 高优先级区块明细只应出现 high
        blocks = out["blocks_by_cell"][f"{DRY}-{DRY}"]
        self.assertTrue(all(b["pre_frames"] == ["high"] for b in blocks))

    def test_same_priority_conflict_lists_all_frames(self):
        bbox = (0, 0, 100, 100)
        records = {
            "pre": [
                r("A", 5, 0, 0, 100, 100, DRY),
                r("B", 5, 0, 0, 40, 40, WATER),  # 同优先级、同处干地+积水
            ],
            "post": [r("P", 5, 0, 0, 100, 100, WATER)],
        }
        out = compute(records, bbox)
        self.assertEqual(cell(out, CONFLICT, WATER)["area"], 1600)
        self.assertEqual(cell(out, DRY, WATER)["area"], 8400)
        blocks = out["blocks_by_cell"][f"{CONFLICT}-{WATER}"]
        frames = sorted(f for b in blocks for f in b["pre_frames"])
        self.assertEqual(frames, ["A", "B"])

    def test_missing_when_no_coverage(self):
        bbox = (0, 0, 100, 100)
        records = {
            "pre": [r("A", 5, 0, 0, 30, 30, DRY)],
            "post": [],
        }
        out = compute(records, bbox)
        # 灾后整期缺判
        self.assertEqual(cell(out, DRY, MISSING)["area"], 900)
        self.assertEqual(cell(out, MISSING, MISSING)["area"], 9100)
        blocks = out["blocks_by_cell"][f"{MISSING}-{MISSING}"]
        self.assertTrue(all(b["pre_frames"] == [] and b["post_frames"] == [] for b in blocks))

    def test_exclusion_recomputes_with_remaining_evidence(self):
        bbox = (0, 0, 100, 100)
        records = {
            "pre": [
                r("low", 1, 0, 0, 100, 100, WATER),
                r("high", 5, 0, 0, 100, 100, DRY),
            ],
            "post": [r("P", 5, 0, 0, 100, 100, WATER)],
        }
        full = compute(records, bbox)
        self.assertEqual(cell(full, DRY, WATER)["area"], 10000)
        after = compute(records, bbox, exclusions={"pre": ["high"], "post": []})
        # high 被排除后，剩余证据 low（积水）生效
        self.assertEqual(cell(after, WATER, WATER)["area"], 10000)
        self.assertEqual(after["periods"]["pre"]["excluded_frames"], ["high"])
        self.assertEqual(after["periods"]["pre"]["used_frames"], ["low"])

    def test_clipping_to_bbox(self):
        bbox = (10, 10, 90, 90)
        records = {
            "pre": [r("A", 5, 0, 0, 200, 200, DRY)],  # 远大于核查范围
            "post": [r("B", 5, 0, 0, 200, 200, WATER)],
        }
        out = compute(records, bbox)
        self.assertEqual(cell(out, DRY, WATER)["area"], 80 * 80)
        self.assertEqual(out["totals"]["bbox_area"], 6400)

    def test_span_invariance_same_record_count(self):
        """记录拓扑相同、跨度放大 1000 倍：网格/区块数相同，面积放大 1e6。"""

        def build(scale):
            bbox = (0, 0, 100 * scale, 100 * scale)
            records = {
                "pre": [r("A", 5, 0, 0, 100 * scale, 100 * scale, DRY)],
                "post": [
                    r("Q1", 5, 0, 0, 60 * scale, 100 * scale, DRY),
                    r("Q2", 5, 60 * scale, 0, 100 * scale, 100 * scale, WATER),
                ],
            }
            return compute(records, bbox)

        small = build(1)
        huge = build(1000)
        self.assertEqual(small["totals"]["grid_cells"], huge["totals"]["grid_cells"])
        self.assertEqual(small["totals"]["block_count"], huge["totals"]["block_count"])
        self.assertEqual(small["totals"]["x_edges"], huge["totals"]["x_edges"])
        self.assertEqual(small["totals"]["y_edges"], huge["totals"]["y_edges"])
        for i in range(4):
            for j in range(4):
                self.assertEqual(
                    huge["matrix"][i][j]["area"],
                    small["matrix"][i][j]["area"] * 1_000_000,
                )

    def test_disjoint_adjacent_rectangles_merge_runs(self):
        bbox = (0, 0, 100, 100)
        records = {
            "pre": [r("A", 5, 0, 0, 100, 100, DRY)],
            "post": [
                r("Q1", 5, 0, 0, 50, 100, WATER),
                r("Q2", 5, 50, 0, 100, 100, WATER),  # 相邻同状态同片号集合不同
            ],
        }
        out = compute(records, bbox)
        # 片号集合不同，不应合并：两个区块，面积各 5000
        blocks = out["blocks_by_cell"][f"{DRY}-{WATER}"]
        self.assertEqual(len(blocks), 2)
        self.assertEqual(sum(b["area"] for b in blocks), 10000)

    def test_identical_frame_dedup_in_detail(self):
        bbox = (0, 0, 10, 10)
        records = {
            "pre": [
                r("A", 5, 0, 0, 10, 10, DRY),
                r("A", 5, 0, 0, 10, 10, DRY),  # 同片号重复行
            ],
            "post": [r("P", 5, 0, 0, 10, 10, WATER)],
        }
        out = compute(records, bbox)
        blocks = out["blocks_by_cell"][f"{DRY}-{WATER}"]
        self.assertEqual(blocks[0]["pre_frames"], ["A"])


class ConnectivityTests(unittest.TestCase):
    BBOX = (0, 0, 100, 100)

    def survey(self, post_records, pre_records=None):
        if pre_records is None:
            pre_records = [r("PRE", 5, 0, 0, 100, 100, DRY)]
        return build_survey({"pre": pre_records, "post": post_records}, self.BBOX)

    def test_corridor_of_water_is_connected(self):
        s = self.survey([
            r("C", 5, 40, 0, 60, 100, WATER),
            r("L", 5, 0, 0, 40, 100, DRY),
            r("R", 5, 60, 0, 100, 100, DRY),
        ])
        out = check_connectivity(s, (50, 10), (50, 90))
        self.assertEqual(out["verdict"], "connected")
        self.assertEqual(out["verdict_label"], "已证实")

    def test_dry_barrier_disconnected_even_with_uncertain_passable(self):
        s = self.survey([
            r("L", 5, 0, 0, 40, 100, WATER),
            r("D", 5, 40, 0, 60, 100, DRY),
            r("R", 5, 60, 0, 100, 100, WATER),
        ])
        out = check_connectivity(s, (20, 50), (80, 50))
        self.assertEqual(out["verdict"], "disconnected")
        self.assertEqual(out["must_cut_groups"], [])

    def test_missing_barrier_pending_with_necessary_group(self):
        # 中段无覆盖（缺判）挡在两点之间
        s = self.survey([
            r("L", 5, 0, 0, 40, 100, WATER),
            r("R", 5, 60, 0, 100, 100, WATER),
        ])
        out = check_connectivity(s, (20, 50), (80, 50))
        self.assertEqual(out["verdict"], "pending")
        self.assertTrue(out["has_necessary_group"])
        self.assertEqual(len(out["must_cut_groups"]), 1)
        g = out["must_cut_groups"][0]
        self.assertEqual((g["xmin"], g["ymin"], g["xmax"], g["ymax"]), (40, 0, 60, 100))
        self.assertEqual(len(out["uncertain_groups"]), 1)

    def test_conflict_is_uncertain_and_grouped(self):
        s = self.survey([
            r("L", 5, 0, 0, 40, 100, WATER),
            r("C1", 5, 40, 0, 60, 100, DRY),
            r("C2", 5, 40, 0, 60, 100, WATER),
            r("R", 5, 60, 0, 100, 100, WATER),
        ])
        out = check_connectivity(s, (20, 50), (80, 50))
        self.assertEqual(out["verdict"], "pending")
        self.assertTrue(out["has_necessary_group"])
        self.assertEqual(len(out["uncertain_groups"]), 1)

    def test_no_single_necessary_group(self):
        # 中段 x20-30 有上下两条缺判通道，y40-60 为干地。
        # 任一片缺判单独判成干地，另一片仍可通行，故没有单片必经。
        post = [
            r("A", 5, 0, 0, 20, 100, WATER),
            r("B", 5, 30, 0, 50, 100, WATER),
            r("D", 5, 20, 40, 30, 60, DRY),
        ]
        s = build_survey(
            {"pre": [r("PRE", 5, 0, 0, 50, 100, DRY)], "post": post}, (0, 0, 50, 100)
        )
        out = check_connectivity(s, (10, 50), (40, 50))
        self.assertEqual(out["verdict"], "pending")
        self.assertFalse(out["has_necessary_group"])
        self.assertEqual(len(out["uncertain_groups"]), 2)
        self.assertIn("没有单片必经", out["summary"])

    def test_measured_water_completes_connection(self):
        s = self.survey([
            r("L", 5, 0, 0, 40, 100, WATER),
            r("R", 5, 60, 0, 100, 100, WATER),
        ])
        measured = [make_measured_rect(
            {"xmin": 40, "ymin": 0, "xmax": 60, "ymax": 100, "kind": "water"}
        )]
        out = check_connectivity(s, (20, 50), (80, 50), measured)
        self.assertEqual(out["verdict"], "connected")

    def test_measured_dry_blocks(self):
        s = self.survey([
            r("L", 5, 0, 0, 40, 100, WATER),
            r("R", 5, 60, 0, 100, 100, WATER),
        ])
        measured = [make_measured_rect(
            {"xmin": 40, "ymin": 0, "xmax": 60, "ymax": 100, "kind": "dry"}
        )]
        out = check_connectivity(s, (20, 50), (80, 50), measured)
        self.assertEqual(out["verdict"], "disconnected")

    def test_measured_only_fills_conflict_and_missing(self):
        # 已确定干地不被实测积水覆盖（实测只补冲突和缺判）
        s = self.survey([
            r("L", 5, 0, 0, 40, 100, WATER),
            r("D", 5, 40, 0, 60, 100, DRY),
            r("R", 5, 60, 0, 100, 100, WATER),
        ])
        measured = [make_measured_rect(
            {"xmin": 40, "ymin": 0, "xmax": 60, "ymax": 100, "kind": "water"}
        )]
        out = check_connectivity(s, (20, 50), (80, 50), measured)
        self.assertEqual(out["verdict"], "disconnected")

    def test_withdraw_when_point_no_longer_water(self):
        s = self.survey([r("W", 5, 0, 0, 100, 100, WATER)])
        # B 在范围外 -> 撤下结论并指出该点
        out = check_connectivity(s, (10, 10), (150, 10))
        self.assertEqual(out["verdict"], "withdrawn")
        self.assertEqual(out["verdict_label"], "已撤下")
        self.assertTrue(out["withdrawn"])
        self.assertFalse(out["points"]["b"]["valid"])
        self.assertIn("选点B", out["summary"])

        # B 改为干地判读 -> 撤下并指出 B
        s2 = self.survey([
            r("W", 5, 0, 0, 50, 100, WATER),
            r("D", 5, 50, 0, 100, 100, DRY),
        ])
        out2 = check_connectivity(s2, (10, 10), (80, 10))
        self.assertTrue(out2["withdrawn"])
        self.assertIn("选点B", out2["summary"])

    def test_measured_kind_validated(self):
        with self.assertRaises(ValueError):
            make_measured_rect({"xmin": 0, "ymin": 0, "xmax": 1, "ymax": 1, "kind": "x"})
        with self.assertRaises(ValueError):
            make_measured_rect({"xmin": 0.5, "ymin": 0, "xmax": 1, "ymax": 1, "kind": "dry"})

    def test_measured_rect_refines_grid_edges(self):
        # 两侧确定积水，中段 x30-70 缺判；实测只覆盖 x40-60。
        # 未细化网格时实测会错误覆盖整个 x30-70 缺判区块，这里验证只剩
        # x30-40 与 x60-70 两段缺判，且二者都是必经（串联）。
        s = self.survey([
            r("L", 5, 0, 0, 30, 100, WATER),
            r("R", 5, 70, 0, 100, 100, WATER),
        ])
        measured = [make_measured_rect(
            {"xmin": 40, "ymin": 0, "xmax": 60, "ymax": 100, "kind": "water"}
        )]
        out = check_connectivity(s, (20, 50), (80, 50), measured)
        self.assertEqual(out["verdict"], "pending")
        rects = sorted(
            (g["xmin"], g["xmax"]) for g in out["uncertain_groups"]
        )
        self.assertEqual(rects, [(30, 40), (60, 70)])
        self.assertTrue(out["has_necessary_group"])
        self.assertEqual(len(out["must_cut_groups"]), 2)

    def test_measured_rect_left_bottom_inside(self):
        # 实测水块覆盖 [40,60)：点 (40,50) 在矩形内（左边计入），
        # 点 (60,50) 已在矩形外（右边不计入）
        s = self.survey([], pre_records=[r("PRE", 5, 0, 0, 100, 100, DRY)])
        measured = [make_measured_rect(
            {"xmin": 40, "ymin": 0, "xmax": 60, "ymax": 100, "kind": "water"}
        )]
        inside = check_connectivity(s, (40, 50), (50, 50), measured)
        self.assertEqual(inside["verdict"], "connected")
        edge = check_connectivity(s, (60, 50), (50, 50), measured)
        self.assertFalse(edge["points"]["a"]["valid"])

    def test_no_points_awaiting(self):
        s = self.survey([r("W", 5, 0, 0, 100, 100, WATER)])
        out = check_connectivity(s, None, None)
        self.assertTrue(out["awaiting_points"])
        self.assertNotIn("withdrawn", out)

    def test_boundary_ownership_left_bottom(self):
        # x=40 恰在两条判读区块的公共边上：判读覆盖包含左边，故该点属于 x>=40 的区块
        s = self.survey([
            r("L", 5, 0, 0, 40, 100, WATER),
            r("R", 5, 40, 0, 100, 100, DRY),
        ])
        out = check_connectivity(s, (40, 50), (20, 50))
        self.assertFalse(out["points"]["a"]["valid"])  # (40,50) 落在右侧干地
        self.assertIn("干地", out["points"]["a"]["reason"])


class CsvParseTests(unittest.TestCase):
    HEADER = "片号,优先级,xmin,ymin,xmax,ymax,判读结果\n"

    def test_parse_chinese_header(self):
        text = self.HEADER + "A1,5,0,0,10,10,干地\nA2,4,1,1,9,9,积水\n"
        recs = parse_csv(text)
        self.assertEqual(len(recs), 2)
        self.assertEqual(recs[0].frame, "A1")
        self.assertEqual(recs[0].result, DRY)
        self.assertEqual(recs[1].result, WATER)

    def test_parse_english_aliases(self):
        text = ("frame,priority,xmin,ymin,xmax,ymax,result\n"
                "F1,3,0,0,5,5,water\nF2,3,0,0,5,5,Dry\n")
        recs = parse_csv(text)
        self.assertEqual(recs[0].result, WATER)
        self.assertEqual(recs[1].result, DRY)

    def test_bad_integer_and_bad_rect(self):
        with self.assertRaises(CSVParseError):
            parse_csv(self.HEADER + "A1,5,0.5,0,10,10,干地\n")
        with self.assertRaises(CSVParseError):
            parse_csv(self.HEADER + "A1,5,10,10,0,0,干地\n")
        with self.assertRaises(CSVParseError):
            parse_csv(self.HEADER + "A1,5,0,0,10,10,未知\n")

    def test_missing_column(self):
        with self.assertRaises(CSVParseError):
            parse_csv("片号,优先级,xmin,ymin,xmax,ymax\nA,1,0,0,1,1\n")

    def test_max_40_records(self):
        rows = [self.HEADER.strip()]
        for i in range(41):
            rows.append(f"F{i},1,0,0,1,1,干地")
        with self.assertRaises(CSVParseError):
            parse_csv("\n".join(rows) + "\n")

    def test_gbk_encoding_path(self):
        from app.logic import decode_csv_bytes

        text = self.HEADER + "片甲,2,0,0,3,3,积水\n"
        recs = parse_csv(decode_csv_bytes(text.encode("gbk")))
        self.assertEqual(recs[0].frame, "片甲")
        self.assertEqual(recs[0].result, WATER)

    def test_empty_file(self):
        with self.assertRaises(CSVParseError):
            parse_csv("")
        with self.assertRaises(CSVParseError):
            parse_csv("\n\n")


if __name__ == "__main__":
    unittest.main(verbosity=2)
