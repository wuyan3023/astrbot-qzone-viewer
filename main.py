import glob
import re as _re
import asyncio
import os
import datetime
import re
import time

from astrbot.api.event import filter, AstrMessageEvent
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import Context, Star, register
from astrbot.core.message.message_event_result import MessageChain

NOTE = (
    "（以下是内部资料，只供你理解，不要复述、不要排版，"
    "不要提“读取/接口/条数/配图N张/视频1段”这类词；"
    "用你自己的口吻把看到的内容说出来）"
)
MAX_POSTS = 20
SNIPPET = 800  # 正文不再只留开头（原来 200 字就砍）
CACHE_TTL = 120
MAX_CAPTION_POSTS = 3
KEYWORDS = ("空间", "动态", "说说", "qq空间", "QQ空间")

CAPTION_PROMPT = "用一句不超过25字的中文描述这张图；图里有文字就照抄出来。"

INSTRUCTION = (
    "\n\n[系统提示] 用户 QQ {uin} 的 QQ 空间内容已由本机插件读取如下，"
    "你必须严格基于这些数据回答：\n"
    "1. 禁止编造数据里没有的内容（不要凭空说出某条说说的标题或文字）。\n"
    "2. 若某条只有日期没有正文/图片，就直说“这条看不到内容”。\n"
    "3. 不要声称无法访问或没有接口，数据已经在下面。\n"
    "<qzone_data>\n{data}\n</qzone_data>"
)


@register("qzone_viewer", "Sulingyan", "让 LLM 读取并理解 QQ 空间动态（含图片与视频抽帧）", "1.0.0")
class QzoneViewer(Star):
    """让 LLM 读取并理解 QQ 空间动态：能取图就用视觉模型看图，视频抽帧后再读。"""

    def __init__(self, context: Context, config=None):
        super().__init__(context)
        self.plugin_config = config or {}
        self._cache = {}
        try:
            self._cleanup_stale_temp()
        except Exception:  # noqa: BLE001
            pass

    # ---------- 基础 ----------

    @staticmethod
    def _fmt_ts(raw):
        try:
            return datetime.datetime.fromtimestamp(int(raw)).strftime("%Y-%m-%d %H:%M")
        except Exception:
            return "时间未知"

    @staticmethod
    def _pick_target(event: AstrMessageEvent, text: str) -> int:
        m = re.search(r"\[At:(\d{5,12})\]", text)
        if m:
            return int(m.group(1))
        for num in re.findall(r"(?<!\d)(\d{5,12})(?!\d)", text):
            return int(num)
        # "你空间/你发的" → 机器人自己的空间；"我空间/我发的" → 提问者
        try:
            if re.search(r"你(?:的)?\s*(?:空间|说说|动态|主页)", text) or re.search(
                r"你(?:之前|刚才|刚|昨天|前天|上次)?发(?:的|了)", text
            ):
                sid = str(event.get_self_id() or "").strip()
                if sid.isdigit():
                    return int(sid)
            return int(event.get_sender_id())
        except Exception:
            return 0

    @staticmethod
    def _explain(wording: str) -> str:
        if "-10031" in wording or "没有权限" in wording:
            return "对方空间设置了访问权限（仅好友可见 / 私密 / 需回答问题），当前账号无权查看。"
        if "响应结构异常" in wording:
            return "该空间没有可读取的公开说说（或全部为私密）。"
        return f"读取失败：{wording[:150]}" if wording else "读取失败：网关未返回原因。"

    async def _call(self, event: AstrMessageEvent, uin: int, num: int):
        bot = getattr(event, "bot", None)
        if bot is None or not hasattr(bot, "call_action"):
            return None, "当前平台不支持调用 OneBot 接口。"
        try:
            # aiocqhttp 的 call_action 只返回 data 字段，失败时抛异常
            resp = await bot.call_action(
                "get_qzone_msg_list", target_uin=int(uin), pos=0, num=int(num)
            )
        except Exception as exc:  # noqa: BLE001
            raw = getattr(exc, "result", None)
            wording = ""
            if isinstance(raw, dict):
                wording = str(raw.get("wording") or raw.get("message") or "")
            if not wording:
                wording = str(exc)
            return None, self._explain(wording)

        if isinstance(resp, dict) and "status" in resp and "msglist" not in resp:
            if resp.get("status") == "ok":
                return resp.get("data") or {}, None
            return None, self._explain(
                str(resp.get("wording") or resp.get("message") or "")
            )
        if isinstance(resp, dict):
            # [诊断] 打印首条说说的字段，确认视频/图片到底放在哪个键里
            try:
                lst = resp.get("msglist") or (resp.get("data") or {}).get("msglist") or []
                if lst:
                    first = lst[0]
                    self.logger.info(
                        "[qzone诊断] 共 %s 条，首条字段：%s", len(lst), sorted(first.keys())
                    )
                    for k in ("images", "video", "videos", "media", "rt_con", "conlist"):
                        v = first.get(k)
                        if isinstance(v, (list, tuple)):
                            self.logger.info(
                                "[qzone诊断] %s: %s 项 → %s", k, len(v), str(v[:2])[:300]
                            )
                        elif v is not None:
                            self.logger.info("[qzone诊断] %s: %s", k, str(v)[:200])
            except Exception as e:  # noqa: BLE001
                try:
                    self.logger.warning("[qzone诊断] 打印字段失败：%s", e)
                except Exception:  # noqa: BLE001
                    pass
            return resp, None
        if isinstance(resp, list):
            return {"msglist": resp}, None
        return None, "网关没有返回可用的说说数据。"

    # ---------- 渲染（含看图） ----------

    @staticmethod
    def _post_media(p):
        """从一条说说里取图片地址与视频地址。"""
        imgs = [u for u in (p.get("images") or []) if u]
        vids = []
        for v in p.get("video") or []:
            if isinstance(v, dict):
                cover = v.get("url1") or v.get("pic_url") or v.get("cover")
                url = v.get("url3") or v.get("url2") or v.get("play_url")
                if cover and cover not in imgs:
                    imgs.append(cover)
                if url:
                    vids.append(url)
            elif isinstance(v, str):
                vids.append(v)
        return imgs, vids

    async def _mosaic_desc(self, urls, kind="图片"):
        """把多张图拼成一张（带编号）再交给视觉模型；失败返回空串。"""
        try:
            import base64
            import io
            import math

            import aiohttp
            from PIL import Image as PILImage
            from PIL import ImageDraw, ImageFont

            prov = self.context.get_provider_by_id("dashscope/qwen3-vl-plus")
            if prov is None:
                return ""
            blobs = []
            async with aiohttp.ClientSession() as sess:
                for u in urls[:9]:
                    try:
                        if isinstance(u, bytes):
                            blobs.append(u)
                            continue
                        async with sess.get(
                            u,
                            headers={"Referer": "https://user.qzone.qq.com/"},
                            timeout=aiohttp.ClientTimeout(total=20),
                        ) as r:
                            if r.status == 200:
                                blobs.append(await r.read())
                    except Exception:  # noqa: BLE001
                        continue
            if not blobs:
                return ""
            if len(blobs) == 1:
                b64 = base64.b64encode(blobs[0]).decode()
                r = await prov.text_chat(
                    prompt=CAPTION_PROMPT,
                    image_urls=["data:image/jpeg;base64," + b64],
                )
                return (getattr(r, "completion_text", "") or "").strip()[:400]

            n = len(blobs)
            cols = math.ceil(math.sqrt(n))
            rows = math.ceil(n / cols)
            cell = 512 if n <= 4 else (448 if n <= 6 else 384)
            gap = 24
            sheet = PILImage.new(
                "RGB",
                (cols * cell + gap * (cols + 1), rows * cell + gap * (rows + 1)),
                (250, 248, 244),
            )
            try:
                font = ImageFont.truetype("arialbd.ttf", int(cell * 0.085))
            except Exception:  # noqa: BLE001
                font = ImageFont.load_default()
            draw = ImageDraw.Draw(sheet)
            for i, b in enumerate(blobs):
                try:
                    im = PILImage.open(io.BytesIO(b)).convert("RGB")
                except Exception:  # noqa: BLE001
                    continue
                im.thumbnail((cell, cell), PILImage.Resampling.LANCZOS)
                bx = gap + (i % cols) * (cell + gap)
                by = gap + (i // cols) * (cell + gap)
                sheet.paste(
                    im, (bx + (cell - im.width) // 2, by + (cell - im.height) // 2)
                )
                draw.rectangle(
                    [bx - 3, by - 3, bx + cell + 3, by + cell + 3],
                    outline=(170, 160, 145),
                    width=3,
                )
                rr = int(cell * 0.055)
                cx, cy = bx + rr + 4, by + rr + 4
                draw.ellipse(
                    [cx - rr, cy - rr, cx + rr, cy + rr], fill=(150, 40, 40)
                )
                lab = str(i + 1)
                tw = draw.textlength(lab, font=font)
                draw.text(
                    (cx - tw / 2, cy - rr * 0.9), lab, font=font, fill=(255, 250, 240)
                )

            buf = io.BytesIO()
            sheet.save(buf, format="JPEG", quality=82)
            data_url = (
                "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()
            )
            r = await prov.text_chat(
                system_prompt=(
                    f"这是一张由 {n} 张{kind}拼成的拼图，每格左上角有红色编号 1~{n}。\n"
                    "逐格描述主体、场景、可辨认文字、情绪；每格一句，最后一句概括整体。\n"
                    "只输出这些，不要客套话。"
                ),
                prompt="请按编号描述这张拼图。",
                image_urls=[data_url],
            )
            return (
                (getattr(r, "completion_text", "") or "")
                .strip()
                .replace("\n", " ")[:600]
            )
        except Exception as e:  # noqa: BLE001
            try:
                self.logger.warning("[qzone] 拼图识图失败：%s", e)
            except Exception:  # noqa: BLE001
                pass
            return ""

    def _dashscope_creds(self):
        """从 AstrBot 配置里取 dashscope 的 key 与 base_url。"""
        try:
            cfg = self.context.get_config() or {}
            for s in cfg.get("provider_sources") or []:
                if str(s.get("id")) == "dashscope":
                    key = s.get("key") or s.get("api_key") or ""
                    if isinstance(key, list):
                        key = key[0] if key else ""
                    base = str(s.get("api_base") or "").rstrip("/")
                    if key:
                        return str(key), base or "https://dashscope.aliyuncs.com/compatible-mode/v1"
        except Exception:  # noqa: BLE001
            pass
        return "", ""

    async def _native_video_desc(self, data, prompt):
        """把整段视频直接交给 qwen3-vl（服务端自己按 2fps 采样）。失败返回空串。"""
        try:
            import base64

            import aiohttp

            key, base = self._dashscope_creds()
            if not key:
                return ""
            data_url = "data:video/mp4;base64," + base64.b64encode(data).decode()
            body = {
                "model": "qwen3-vl-plus",
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "video_url", "video_url": {"url": data_url}},
                            {"type": "text", "text": prompt},
                        ],
                    }
                ],
                "max_tokens": 600,
            }
            async with aiohttp.ClientSession() as sess:
                async with sess.post(
                    base + "/chat/completions",
                    json=body,
                    headers={"Authorization": "Bearer " + key},
                    timeout=aiohttp.ClientTimeout(total=180),
                ) as r:
                    if r.status != 200:
                        txt = await r.text()
                        try:
                            self.logger.warning(
                                "[qzone] 原生视频识别 HTTP %s：%s", r.status, txt[:200]
                            )
                        except Exception:  # noqa: BLE001
                            pass
                        return ""
                    d = await r.json()
            out = (d.get("choices") or [{}])[0].get("message", {}).get("content", "")
            out = (out or "").strip()
            if out:
                try:
                    usage = d.get("usage") or {}
                    self.logger.info(
                        "[qzone] 原生视频识别成功，video_tokens=%s",
                        (usage.get("prompt_tokens_details") or {}).get("video_tokens"),
                    )
                except Exception:  # noqa: BLE001
                    pass
            return out[:800]
        except Exception as e:  # noqa: BLE001
            try:
                self.logger.warning("[qzone] 原生视频识别失败，退回抽帧：%s", e)
            except Exception:  # noqa: BLE001
                pass
            return ""

    async def _scene_cuts(self, exe, mp4, dur):
        """镜头切点（ffmpeg scene 检测）。"""
        try:
            p = await asyncio.create_subprocess_exec(
                exe,
                "-hide_banner",
                "-i",
                mp4,
                "-vf",
                "select='gt(scene,0.08)',showinfo",
                "-f",
                "null",
                "-",
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            _, err = await asyncio.wait_for(p.communicate(), timeout=120)
            cuts = sorted(
                {
                    float(x)
                    for x in _re.findall(r"pts_time:([0-9.]+)", err.decode("utf8", "ignore"))
                }
            )
            return [c for c in cuts if 0.3 < c < max(0.6, dur - 0.3)]
        except Exception:  # noqa: BLE001
            return []

    async def _text_events(self, exe, mp4, tmpdir):
        """按 2fps 采样，比对画面下部字幕带的变化，返回 [(时间, 权重)]。"""
        events = []
        try:
            sub_dir = os.path.join(tmpdir, "txt")
            os.makedirs(sub_dir, exist_ok=True)
            p = await asyncio.create_subprocess_exec(
                exe,
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                mp4,
                "-vf",
                "fps=2,scale=320:-1",
                os.path.join(sub_dir, "s_%04d.jpg"),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(p.wait(), timeout=180)
            files = sorted(glob.glob(os.path.join(sub_dir, "s_*.jpg")))
            if not files:
                return events
            from PIL import Image, ImageChops, ImageStat

            ref = None
            prev = None
            for i, f in enumerate(files):
                try:
                    im = Image.open(f).convert("L")
                except Exception:  # noqa: BLE001
                    continue
                w, h = im.size
                band = im.crop((0, int(h * 0.28), w, h))
                if ref is None:
                    ref, prev = band, im
                    continue
                band_d = ImageStat.Stat(ImageChops.difference(band, ref)).mean[0]
                full_d = ImageStat.Stat(ImageChops.difference(im, prev)).mean[0]
                # 字幕带变化明显、而整屏几乎不动 → 字幕换行/变长（不是转场）
                if band_d > 8 and full_d < 6:
                    events.append((round(i / 2.0, 2), 2.0 + band_d / 10.0))
                    ref = band
                prev = im
            return events
        except Exception as e:  # noqa: BLE001
            try:
                self.logger.warning("[qzone] 字幕变化检测失败：%s", e)
            except Exception:  # noqa: BLE001
                pass
            return events

    @staticmethod
    def _select_times(cands, cap=12, gap=1.2):
        """按权重挑选时间点，彼此至少隔 gap 秒。"""
        chosen = []
        for t, w in sorted(cands, key=lambda x: -x[1]):
            if all(abs(t - s) > gap for s in chosen):
                chosen.append(t)
            if len(chosen) >= cap:
                break
        chosen.sort()
        return chosen

    async def _video_times(self, exe, mp4, dur, tmpdir):
        """按镜头 + 字幕页选时间点。

        关键改动：字幕页判定用"与上一页参考帧的累计差异"，
        慢速淡入/逐字打出的页面也能被识别（逐帧差异太小会漏）。
        """
        cuts = await self._scene_cuts(exe, mp4, dur)
        bounds = [0.0] + [c for c in cuts if c > 0.6] + [dur]
        shots = [(bounds[i], bounds[i + 1]) for i in range(len(bounds) - 1)]
        shots = [s for s in shots if s[1] - s[0] >= 0.8]

        sub = os.path.join(tmpdir, "sm")
        os.makedirs(sub, exist_ok=True)
        p = await asyncio.create_subprocess_exec(
            exe, "-hide_banner", "-loglevel", "error", "-i", mp4,
            "-vf", "fps=2,scale=200:-1", os.path.join(sub, "s_%05d.jpg"),
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
        await asyncio.wait_for(p.wait(), timeout=300)
        files = sorted(glob.glob(os.path.join(sub, "s_*.jpg")))
        if not files:
            return [dur * (i + 0.5) / 6 for i in range(6)]

        from PIL import Image, ImageChops, ImageStat

        picks: list[tuple[float, float]] = []
        for a, b in shots:
            idx = [i for i in range(len(files)) if a <= i / 2.0 < b]
            if not idx:
                picks.append((max(a, b - 0.35), b - a))
                continue
            # 第一页：镜头开始后 1.2 秒，此时首句基本打完
            first_t = min(b - 0.6, a + 1.2)
            if first_t > a:
                picks.append((first_t, (b - a) + 2.0))

            ref = None
            last_pick = first_t
            for i in idx:
                try:
                    im = Image.open(files[i]).convert("L")
                except Exception:  # noqa: BLE001
                    continue
                w, h = im.size
                band = im.crop((0, int(h * 0.28), w, h))
                if ref is None:
                    ref = band
                    continue
                d = ImageStat.Stat(ImageChops.difference(band, ref)).mean[0]
                if d > 10:  # 与上一页差别够大 → 换页；取换页前一帧（上一页已打完）
                    t = max(a, (i - 1) / 2.0)
                    if last_pick is None or t - last_pick > 0.8:
                        picks.append((t, (b - a) + 2.0))
                        last_pick = t
                    ref = band

            # 长镜头兜底：每 2.5 秒补一帧（防止长页/多页漏掉）
            if b - a > 5.0:
                t = a + 2.5
                while t < b - 0.6:
                    picks.append((t, 3.0))
                    t += 2.5

            # 镜头末尾：最后一页应已打完
            end_t = max(a, b - 0.35)
            if last_pick is None or end_t - last_pick > 0.8:
                picks.append((end_t, b - a))

        # 长视频（>60 秒）：按时间分成 12 段，每段取权重最高的一个 →
        # 避免"一个超长镜头把 12 个名额全吃掉、只看到开头"
        if dur > 60:
            n = 12
            chosen = []
            for k in range(n):
                lo, hi = dur * k / n, dur * (k + 1) / n
                inside = [(w, t) for t, w in picks if lo <= t < hi]
                if inside:
                    inside.sort(key=lambda x: -x[0])
                    chosen.append(inside[0][1])
                else:
                    chosen.append((lo + hi) / 2.0)
            chosen.sort()
            return chosen

        picks.sort(key=lambda x: -x[1])
        chosen: list[float] = []
        chosen_bands = []
        for t, _w in picks:
            if not all(abs(t - c) > 0.9 for c in chosen):
                continue
            # 字幕内容与已选帧几乎相同 → 跳过，把名额留给新页面
            try:
                i = max(0, min(len(files) - 1, int(round(t * 2))))
                im = Image.open(files[i]).convert("L")
                w, h = im.size
                band = im.crop((0, int(h * 0.28), w, h))
                dup = False
                for prev_band in chosen_bands:
                    diff = ImageChops.difference(band, prev_band)
                    hist = diff.histogram()
                    changed = sum(hist[30:]) / float(band.size[0] * band.size[1])
                    if changed < 0.004:  # 明显变化的像素不足 0.4% → 视为同一页
                        dup = True
                        break
                if dup:
                    continue
                chosen_bands.append(band)
            except Exception:  # noqa: BLE001
                pass
            chosen.append(t)
            if len(chosen) >= 12:
                break
        chosen.sort()
        return chosen if chosen else [dur * (i + 0.5) / 6 for i in range(6)]

    async def _strip_jpeg(self, exe, mp4, times, tmpdir):
        """把选中时刻的字幕带裁下来拼成一张长图（原宽 900，字看得清）。"""
        try:
            import io

            from PIL import Image, ImageDraw, ImageFont

            rows = []
            for i, t in enumerate(times):
                out = os.path.join(tmpdir, f"b_{i + 1:02d}.jpg")
                p = await asyncio.create_subprocess_exec(
                    exe, "-hide_banner", "-loglevel", "error",
                    "-ss", f"{t:.2f}", "-i", mp4, "-frames:v", "1", out,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                await asyncio.wait_for(p.wait(), timeout=20)
                if not os.path.exists(out):
                    continue
                im = Image.open(out)
                w, h = im.size
                band = im.crop((0, int(h * 0.28), w, h)).convert("RGB")
                band = band.resize(
                    (900, max(1, int(band.height * 900 / band.width))),
                    Image.Resampling.LANCZOS,
                )
                rows.append((i + 1, t, band))
            if not rows:
                return b""
            row_h = max(b.height for _, _, b in rows) + 26
            sheet = Image.new("RGB", (900, row_h * len(rows)), (20, 20, 22))
            draw = ImageDraw.Draw(sheet)
            try:
                font = ImageFont.truetype("arialbd.ttf", 20)
            except Exception:  # noqa: BLE001
                font = ImageFont.load_default()
            for idx, (num, t, band) in enumerate(rows):
                y = idx * row_h
                sheet.paste(band, (0, y + 24))
                draw.text((6, y + 2), f"#{num}  {t:.1f}s", font=font, fill=(255, 220, 120))
            buf = io.BytesIO()
            sheet.save(buf, format="JPEG", quality=88)
            return buf.getvalue()
        except Exception as e:  # noqa: BLE001
            try:
                self.logger.warning("[qzone] 字幕条生成失败：%s", e)
            except Exception:  # noqa: BLE001
                pass
            return b""

    def _cleanup_stale_temp(self):
        """清掉以前留下的临时抽帧目录（超过 2 小时的），避免越攒越多。"""
        try:
            import glob as _g
            import shutil as _sh
            import tempfile as _tf
            import time as _t

            now = _t.time()
            for pat in ("qzv_*", "qzvid_*", "qzvtest_*"):
                for d in _g.glob(os.path.join(_tf.gettempdir(), pat)):
                    try:
                        if os.path.isdir(d) and now - os.path.getmtime(d) > 7200:
                            _sh.rmtree(d, ignore_errors=True)
                    except Exception:  # noqa: BLE001
                        continue
        except Exception:  # noqa: BLE001
            pass

    async def _grab_frames_once(self, exe, src, dur, tmpdir, width=640):
        """一次连接把视频抽成序列帧（本地分析用）。返回 [(时间, 路径)]。"""
        import glob

        try:
            if dur <= 0:
                return []
            # 帧率按总帧数上限自适应：长视频降帧率，避免抽太多
            target = 240  # 总帧数上限：少写文件、少占磁盘
            fps = 3.0 if dur <= 60 else max(0.4, min(3.0, target / dur))
            sub = os.path.join(tmpdir, "seq")
            os.makedirs(sub, exist_ok=True)
            p = await asyncio.create_subprocess_exec(
                exe, "-hide_banner", "-loglevel", "error", "-i", src,
                "-vf", f"fps={fps:.3f},scale={width}:-1",
                os.path.join(sub, "g_%05d.jpg"),
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(p.wait(), timeout=180)
            files = sorted(glob.glob(os.path.join(sub, "g_*.jpg")))
            step = 1.0 / fps if fps > 0 else 0.5
            out = [(i * step, f) for i, f in enumerate(files)]
            self.logger.info(
                "[qzone] 一次连接抽帧：%s 张（fps=%.2f，用时约 %.0fs 视频）",
                len(out), fps, dur,
            )
            return out
        except Exception as e:  # noqa: BLE001
            self.logger.warning("[qzone] 一次连接抽帧失败：%s", e)
            return []

    def _pick_times_local(self, seq, dur, cap=12):
        """用本地序列帧选时间点：镜头切换 + 字幕页（只读本地图，不再联网）。"""
        try:
            from PIL import Image, ImageChops, ImageStat

            if not seq:
                return []
            small = []
            for t, f in seq:
                try:
                    im = Image.open(f).convert("L")
                    small.append((t, im.resize((160, max(1, int(im.height * 160 / im.width))))))
                except Exception:  # noqa: BLE001
                    continue
            if not small:
                return []

            picks: list[tuple[float, float]] = []
            ref_band = None
            prev = None
            shot_start = small[0][0]
            last_pick = None
            for t, im in small:
                w, h = im.size
                band = im.crop((0, int(h * 0.28), w, h))
                if prev is None:
                    prev = im
                    ref_band = band
                    continue
                full_d = ImageStat.Stat(ImageChops.difference(im, prev)).mean[0]
                band_d = ImageStat.Stat(ImageChops.difference(band, ref_band)).mean[0]

                # 镜头切换：整屏大变化
                if full_d > 18:
                    picks.append((max(shot_start, t - 0.4), 6.0))
                    shot_start = t
                    ref_band = band
                    last_pick = t
                # 字幕页：字幕带相对上一页变化明显
                elif band_d > 10:
                    if last_pick is None or t - last_pick > 0.8:
                        picks.append((max(shot_start, t - 0.35), 5.0))
                        last_pick = t
                    ref_band = band
                prev = im

            # 首帧 + 长间隔兜底
            picks.append((small[0][0] + 1.0, 4.0))
            if dur > 5:
                t = 2.5
                while t < dur - 0.6:
                    picks.append((t, 2.0))
                    t += 2.5
            picks.append((max(0.0, dur - 0.35), 4.0))

            picks.sort(key=lambda x: -x[1])
            chosen: list[float] = []
            for t, _w in picks:
                if all(abs(t - c) > 0.9 for c in chosen):
                    chosen.append(t)
                if len(chosen) >= cap:
                    break
            chosen.sort()
            return chosen
        except Exception as e:  # noqa: BLE001
            try:
                self.logger.warning("[qzone] 本地选点失败：%s", e)
            except Exception:  # noqa: BLE001
                pass
            return []

    async def _build_from_seq(self, seq, times, tmpdir):
        """从已抽好的序列帧里，就近取帧做画面九宫格与字幕条。"""
        try:
            import io

            from PIL import Image as PILImage, ImageDraw, ImageFont

            if not seq:
                return b"", b""
            picked = []
            for t in times:
                nearest = min(seq, key=lambda x: abs(x[0] - t))
                picked.append((t, nearest[1]))
            if not picked:
                return b"", b""

            # 画面九宫格
            n = len(picked)
            import math

            cols = math.ceil(math.sqrt(n))
            rows = math.ceil(n / cols)
            cell = 384 if n > 6 else (448 if n > 4 else 512)
            gap = 24
            sheet = PILImage.new(
                "RGB",
                (cols * cell + gap * (cols + 1), rows * cell + gap * (rows + 1)),
                (250, 248, 244),
            )
            try:
                font = ImageFont.truetype("arialbd.ttf", int(cell * 0.085))
            except Exception:  # noqa: BLE001
                font = ImageFont.load_default()
            draw = ImageDraw.Draw(sheet)
            for i, (_t, f) in enumerate(picked):
                im = PILImage.open(f).convert("RGB")
                im.thumbnail((cell, cell), PILImage.Resampling.LANCZOS)
                bx = gap + (i % cols) * (cell + gap)
                by = gap + (i // cols) * (cell + gap)
                sheet.paste(im, (bx + (cell - im.width) // 2, by + (cell - im.height) // 2))
                draw.rectangle(
                    [bx - 3, by - 3, bx + cell + 3, by + cell + 3],
                    outline=(170, 160, 145), width=3,
                )
                rr = int(cell * 0.055)
                cx, cy = bx + rr + 4, by + rr + 4
                draw.ellipse([cx - rr, cy - rr, cx + rr, cy + rr], fill=(150, 40, 40))
                lab = str(i + 1)
                tw = draw.textlength(lab, font=font)
                draw.text((cx - tw / 2, cy - rr * 0.9), lab, font=font, fill=(255, 250, 240))
            buf = io.BytesIO()
            sheet.save(buf, format="JPEG", quality=82)
            mosaic = buf.getvalue()

            # 字幕条
            rows2 = []
            for i, (t, f) in enumerate(picked):
                im = PILImage.open(f).convert("RGB")
                w, h = im.size
                band = im.crop((0, int(h * 0.28), w, h))
                band = band.resize(
                    (900, max(1, int(band.height * 900 / band.width))),
                    PILImage.Resampling.LANCZOS,
                )
                rows2.append((i + 1, t, band))
            row_h = max(b.height for _, _, b in rows2) + 26
            sheet2 = PILImage.new("RGB", (900, row_h * len(rows2)), (20, 20, 22))
            draw2 = ImageDraw.Draw(sheet2)
            try:
                font2 = ImageFont.truetype("arialbd.ttf", 20)
            except Exception:  # noqa: BLE001
                font2 = ImageFont.load_default()
            for idx, (num, t, band) in enumerate(rows2):
                y = idx * row_h
                sheet2.paste(band, (0, y + 24))
                draw2.text((6, y + 2), f"#{num}  {t:.1f}s", font=font2, fill=(255, 220, 120))
            buf2 = io.BytesIO()
            sheet2.save(buf2, format="JPEG", quality=88)
            return mosaic, buf2.getvalue()
        except Exception as e:  # noqa: BLE001
            try:
                self.logger.warning("[qzone] 序列帧拼图失败：%s", e)
            except Exception:  # noqa: BLE001
                pass
            return b"", b""

    async def _probe_duration(self, exe, src):
        """读时长；本地文件或网址都行。"""
        try:
            p = await asyncio.create_subprocess_exec(
                exe, "-hide_banner", "-i", src,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            _, err = await asyncio.wait_for(p.communicate(), timeout=20)
            m = _re.search(
                r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)",
                err.decode("utf8", "ignore"),
            )
            if m:
                return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
        except Exception:  # noqa: BLE001
            pass
        return 0.0

    async def _native_video_url(self, url, prompt):
        """把视频网址直接交给 qwen3-vl（不下载，服务端自己拉）。"""
        try:
            import aiohttp

            key, base = self._dashscope_creds()
            if not key:
                return ""
            body = {
                "model": "qwen3-vl-plus",
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "video_url", "video_url": {"url": url}},
                            {"type": "text", "text": prompt},
                        ],
                    }
                ],
                "max_tokens": 600,
            }
            async with aiohttp.ClientSession() as sess:
                async with sess.post(
                    base + "/chat/completions",
                    json=body,
                    headers={"Authorization": "Bearer " + key},
                    timeout=aiohttp.ClientTimeout(total=90),
                ) as r:
                    if r.status != 200:
                        txt = await r.text()
                        self.logger.info(
                            "[qzone] 直读网址 HTTP %s：%s", r.status, txt[:150]
                        )
                        return ""
                    d = await r.json()
            out = ((d.get("choices") or [{}])[0].get("message", {}) or {}).get(
                "content", ""
            )
            out = (out or "").strip()
            if out:
                vt = (d.get("usage") or {}).get("prompt_tokens_details") or {}
                self.logger.info(
                    "[qzone] 直读网址成功，video_tokens=%s", vt.get("video_tokens")
                )
            return out[:800]
        except Exception as e:  # noqa: BLE001
            self.logger.info("[qzone] 直读网址失败：%s", e)
            return ""

    def _ffmpeg_exe(self) -> str:
        """ffmpeg 路径：优先插件配置，其次环境变量，最后走 PATH。"""
        try:
            p = (self.plugin_config or {}).get("ffmpeg_path") or os.environ.get("FFMPEG_PATH") or ""
            if p and os.path.exists(p):
                return p
        except Exception:  # noqa: BLE001
            pass
        return "ffmpeg"

    async def _video_desc(self, url):
        """优先"在线看"：网址直读 / 远程抽帧；失败才下载。"""
        import shutil
        import tempfile

        tmpdir = tempfile.mkdtemp(prefix="qzv_")
        try:
            exe = self._ffmpeg_exe()
            dur = await self._probe_duration(exe, url)
            self.logger.info("[qzone] 视频时长 %.1f 秒（在线探测）", dur or 0)

            # ① 短、小 → 直接让模型读网址
            if dur and dur <= 20:
                native = await self._native_video_url(
                    url,
                    "请按时间顺序说清这条视频：开头、中间、结尾各发生什么，"
                    "画面有哪些变化（人物/场景/字幕/转场），整体什么风格。300 字以内。",
                )
                if native:
                    return native

            # ② 长视频 → 只连一次，整段抽成序列帧，之后全部本地处理
            seq = await self._grab_frames_once(exe, url, dur, tmpdir)
            if seq:
                times = self._pick_times_local(seq, dur)
                self.logger.info(
                    "[qzone] 本地选点 %s 个：%s",
                    len(times), [round(x, 1) for x in times],
                )
                mosaic, strip = await self._build_from_seq(seq, times, tmpdir)
                if mosaic or strip:
                    # 图片已经拼进两张图里了，序列帧立刻删掉，别留在本地
                    try:
                        import shutil as _sh

                        _sh.rmtree(os.path.join(tmpdir, "seq"), ignore_errors=True)
                    except Exception:  # noqa: BLE001
                        pass
                    return await self._describe_pair(
                        mosaic, strip, len(times), len(times)
                    )

            # ③ 在线失败 → 退回下载（原来那条路）
            self.logger.info("[qzone] 在线取帧失败，改下载")
            import aiohttp

            mp4 = os.path.join(tmpdir, "v.mp4")
            data = b""
            async with aiohttp.ClientSession() as sess:
                for hdrs in (
                    {"Referer": "https://user.qzone.qq.com/", "User-Agent": "Mozilla/5.0"},
                    {"User-Agent": "Mozilla/5.0"},
                    {},
                ):
                    try:
                        async with sess.get(
                            url, headers=hdrs,
                            timeout=aiohttp.ClientTimeout(total=12),
                        ) as r:
                            body = await r.read()
                            if r.status == 200 and len(body) >= 10_000:
                                data = body
                                break
                    except Exception:  # noqa: BLE001
                        continue
            if not data:
                return ""
            with open(mp4, "wb") as f:
                f.write(data)
            dur = await self._probe_duration(exe, mp4)
            times = await self._video_times(exe, mp4, dur, tmpdir)
            frames = []
            for i, t in enumerate(times[:12]):
                out = os.path.join(tmpdir, f"d_{i + 1:02d}.jpg")
                try:
                    p = await asyncio.create_subprocess_exec(
                        exe, "-hide_banner", "-loglevel", "error",
                        "-ss", f"{t:.2f}", "-i", mp4, "-frames:v", "1",
                        "-vf", "scale=384:-1", out,
                        stdout=asyncio.subprocess.DEVNULL,
                        stderr=asyncio.subprocess.DEVNULL,
                    )
                    await asyncio.wait_for(p.wait(), timeout=20)
                except Exception:  # noqa: BLE001
                    continue
                if os.path.exists(out):
                    frames.append(out)
            if not frames:
                return ""
            mosaic = await self._mosaic_jpeg(frames)
            strip = await self._strip_jpeg(exe, mp4, times[:12], tmpdir)
            return await self._describe_pair(mosaic, strip, len(frames), len(times))
        except Exception as e:  # noqa: BLE001
            try:
                self.logger.warning("[qzone] 视频识别失败：%s", e)
            except Exception:  # noqa: BLE001
                pass
            return ""
        finally:
            try:
                shutil.rmtree(tmpdir, ignore_errors=True)
            except Exception:  # noqa: BLE001
                pass

    async def _mosaic_jpeg(self, frames):
        """把抽到的帧拼成带编号的九宫格，返回 JPEG bytes。"""
        try:
            import base64
            import io
            import math

            from PIL import Image as PILImage, ImageDraw, ImageFont

            n = len(frames)
            cols = math.ceil(math.sqrt(n))
            rows = math.ceil(n / cols)
            cell = 384 if n > 6 else (448 if n > 4 else 512)
            gap = 24
            sheet = PILImage.new(
                "RGB",
                (cols * cell + gap * (cols + 1), rows * cell + gap * (rows + 1)),
                (250, 248, 244),
            )
            try:
                font = ImageFont.truetype("arialbd.ttf", int(cell * 0.085))
            except Exception:  # noqa: BLE001
                font = ImageFont.load_default()
            draw = ImageDraw.Draw(sheet)
            for i, f in enumerate(frames):
                im = PILImage.open(f).convert("RGB")
                im.thumbnail((cell, cell), PILImage.Resampling.LANCZOS)
                bx = gap + (i % cols) * (cell + gap)
                by = gap + (i // cols) * (cell + gap)
                sheet.paste(im, (bx + (cell - im.width) // 2, by + (cell - im.height) // 2))
                draw.rectangle(
                    [bx - 3, by - 3, bx + cell + 3, by + cell + 3],
                    outline=(170, 160, 145),
                    width=3,
                )
                rr = int(cell * 0.055)
                cx, cy = bx + rr + 4, by + rr + 4
                draw.ellipse([cx - rr, cy - rr, cx + rr, cy + rr], fill=(150, 40, 40))
                lab = str(i + 1)
                tw = draw.textlength(lab, font=font)
                draw.text(
                    (cx - tw / 2, cy - rr * 0.9), lab, font=font, fill=(255, 250, 240)
                )
            buf = io.BytesIO()
            sheet.save(buf, format="JPEG", quality=82)
            return buf.getvalue()
        except Exception:  # noqa: BLE001
            return b""

    async def _describe_pair(self, mosaic, strip, n_frames, n_times):
        """两张图一起给视觉模型：画面九宫格 + 字幕条。"""
        try:
            import base64

            prov = self.context.get_provider_by_id("dashscope/qwen3-vl-plus")
            if prov is None:
                return ""
            urls = []
            if mosaic:
                urls.append("data:image/jpeg;base64," + base64.b64encode(mosaic).decode())
            if strip:
                urls.append("data:image/jpeg;base64," + base64.b64encode(strip).decode())
            r = await prov.text_chat(
                system_prompt=(
                    "你要看懂一段视频。第一张图是画面九宫格（编号1~%d，按时间先后）；"
                    "第二张是同一批时刻的字幕带（#编号与时间，窄条内容为原片字幕）。\n"
                    "请按时间顺序讲清：①每格画面发生了什么；②对应字幕文字（照录，没有就略过）；"
                    "③整体剧情推进与风格。共 300~400 字，不要逐帧机械罗列。"
                )
                % max(1, n_frames),
                prompt="请看这两张图，讲清这段视频。",
                image_urls=urls,
            )
            return (r.completion_text or "").strip()[:900]
        except Exception as e:  # noqa: BLE001
            try:
                self.logger.warning("[qzone] 画面+字幕联合识别失败：%s", e)
            except Exception:  # noqa: BLE001
                pass
            return ""

    @staticmethod
    def _post_media_obj(p):
        """从 qzone 插件的 Post 对象里取图片/视频。"""
        imgs = [u for u in (getattr(p, "images", None) or []) if u]
        vids = [u for u in (getattr(p, "videos", None) or []) if u]
        return imgs, vids

    async def _cover_caption(self, p):
        """只识别封面一张图，返回 {tid: 描述}。"""
        try:
            imgs, _ = self._post_media_obj(p)
            if not imgs:
                return {}
            prov = self.context.get_provider_by_id("dashscope/qwen3-vl-plus")
            if prov is None:
                return {}
            r = await prov.text_chat(
                prompt=CAPTION_PROMPT,
                image_urls=imgs[:1],
            )
            txt = (getattr(r, "completion_text", "") or "").strip().replace("\n", " ")
            return {str(getattr(p, "tid", "") or ""): txt[:200]} if txt else {}
        except Exception as e:  # noqa: BLE001
            try:
                self.logger.info("[qzone] 封面识别失败：%s", e)
            except Exception:  # noqa: BLE001
                pass
            return {}

    async def _captions_obj(self, posts):
        """对 qzone 插件的 Post 对象做识图/识视频。"""
        result = {}
        try:
            prov = self.context.get_provider_by_id("dashscope/qwen3-vl-plus")
        except Exception:  # noqa: BLE001
            prov = None
        if prov is None:
            return result
        for p in posts:
            if len(result) >= MAX_CAPTION_POSTS:
                break
            imgs, vids = self._post_media_obj(p)
            if not imgs and not vids:
                continue
            parts = []
            if imgs:
                d = await self._mosaic_desc(imgs)
                if d:
                    parts.append(d)
            if vids:
                d = await self._video_desc(vids[0])
                if d:
                    parts.append(d)
                else:
                    parts.append("（带视频，但画面没读出来）")
            if parts:
                result[str(getattr(p, "tid", "") or "")] = " ".join(parts)
        return result

    async def _render_posts(self, posts, uin, captions=None):
        """用 qzone 插件的 Post 列表渲染（含图片/视频描述）。"""
        if not posts:
            return f"QQ {uin} 的空间里没有可读取的公开说说。"
        captions = captions or {}
        lines = [NOTE.strip(), f"他最近发的 {len(posts)} 条说说（资料，不必复述编号与时间）："]
        for i, p in enumerate(posts, 1):
            text = (getattr(p, "text", "") or "").strip().replace("\n", " ")
            if len(text) > SNIPPET:
                text = text[:SNIPPET] + "…"
            imgs, vids = self._post_media_obj(p)
            cap = captions.get(str(getattr(p, "tid", "") or ""))
            if text and cap:
                body = f"{text}（配图/视频内容：{cap}）"
            elif text:
                body = text
            elif cap:
                body = f"（图片内容：{cap}）"
            elif imgs:
                body = f"（无文字，{len(imgs)}张图但读不到图片）"
            elif vids:
                body = "（无文字，只有一段视频，画面没读出来）"
            else:
                body = "（这条只有日期，接口没返回正文和图片）"
            ts = int(getattr(p, "create_time", 0) or 0)
            lines.append(f"{i}. [{self._fmt_ts(ts)}] {body}")
        return "\n".join(lines)

    _bg_sent: dict = {}

    async def _bg_video_followup(self, event, uin, num=1):
        """后台解析最新一条视频，好了再用她的口吻补一句（不受工具 30 秒限制）。"""
        try:
            posts = None
            try:
                meta = self.context.get_registered_star("astrbot_plugin_qzone")
                qz = getattr(meta, "star_cls", None) if meta else None
                svc = getattr(qz, "service", None)
                if svc is not None:
                    posts = await asyncio.wait_for(
                        svc.query_feeds(
                            target_id=str(uin), pos=0, num=num, with_detail=True
                        ),
                        timeout=25,
                    )
            except Exception as e:  # noqa: BLE001
                self.logger.warning("[qzone] 后台取详情失败：%s", e)
            if not posts:
                return

            desc = ""
            for p in posts[:2]:
                _, vids = self._post_media_obj(p)
                if not vids:
                    continue
                desc = await self._video_desc(vids[0])
                if desc:
                    break
            if not desc:
                self.logger.info("[qzone] 后台视频解析为空，回一句打不开")
                try:
                    await event.bot.call_action(
                        "send_private_msg",
                        user_id=int(uin),
                        message="那条视频我这边打不开，画面读不出来，你讲给我听吧。",
                    )
                except Exception:  # noqa: BLE001
                    pass
                return

            import time as _t

            key = f"{uin}:{(desc or '')[:40]}"
            if _t.time() - float(self._bg_sent.get(key, 0)) < 600:
                self.logger.info("[qzone] 同一条视频刚补过，跳过")
                return
            line = await self._phrase_in_voice(desc)
            if not line:
                return
            self._bg_sent[key] = _t.time()
            try:
                await event.bot.call_action(
                    "send_private_msg", user_id=int(uin), message=line
                )
                self.logger.info("[qzone] 已补发视频解读：%s", line[:60])
            except Exception as e:  # noqa: BLE001
                self.logger.warning("[qzone] 补发失败：%s", e)
        except Exception as e:  # noqa: BLE001
            self.logger.warning("[qzone] 后台视频任务异常：%s", e)

    async def _phrase_in_voice(self, desc):
        """把视频描述改写成她的一句口语（不提接口/解析）。"""
        try:
            prov = None
            try:
                prov = self.context.get_using_provider()
            except Exception:  # noqa: BLE001
                prov = None
            if prov is None:
                return ""
            r = await asyncio.wait_for(
                prov.text_chat(
                    system_prompt=(
                        "你在跟喜欢的人聊微信。你刚看完他发的一段视频，"
                        "用你自己的口吻说一句你看到了什么，可以带一点情绪。\n"
                        "要求：40 字以内；不提'解析/识别/接口/内容如下'；不列条目；"
                        "只用第一人称口语。"
                    ),
                    prompt=f"视频内容：{desc}",
                ),
                timeout=25,
            )
            return (r.completion_text or "").strip().replace("\n", "")[:120]
        except Exception as e:  # noqa: BLE001
            self.logger.warning("[qzone] 生成口吻失败：%s", e)
            return ""

    async def _fetch_via_qzone_plugin(self, event, uin, num):
        """借 astrbot_plugin_qzone 的 cookie 详情接口（认视频/配图）。失败返回 None。"""
        try:
            meta = self.context.get_registered_star("astrbot_plugin_qzone")
            qz = getattr(meta, "star_cls", None) if meta else None
            svc = getattr(qz, "service", None)
            if svc is None:
                return None
            posts = await asyncio.wait_for(
                svc.query_feeds(
                    target_id=str(uin), pos=0, num=min(int(num), 3), with_detail=True
                ),
                timeout=12,
            )
            try:
                with_media = sum(
                    1
                    for p_ in posts
                    if (getattr(p_, "images", None) or getattr(p_, "videos", None))
                )
                self.logger.info(
                    "[qzone] 详情成功：%s 条，带媒体 %s 条", len(posts), with_media
                )
            except Exception:  # noqa: BLE001
                pass
            if not posts:
                return f"QQ {uin} 的空间里没有可读取的公开说说。"
            # 前台只识别封面（快），视频交给后台，避免工具 30 秒超时
            caps = {}
            try:
                newest = posts[0]
                imgs, vids_new = self._post_media_obj(newest)
                # 有视频就交给后台整段读，前台不再看封面（避免两次结论不一致）
                if imgs and not vids_new:
                    caps = await asyncio.wait_for(
                        self._cover_caption(newest), timeout=10
                    )
            except Exception as e:  # noqa: BLE001
                self.logger.info("[qzone] 封面识别跳过：%s", e)

            # 短视视频（≤20 秒）：前台直接读网址，一条消息就能答
            try:
                vids = self._post_media_obj(posts[0])[1] if posts else []
                if vids:
                    exe = self._ffmpeg_exe()
                    dur = await self._probe_duration(exe, vids[0])
                    if dur and dur <= 20:
                        vdesc = await asyncio.wait_for(
                            self._native_video_url(
                                vids[0],
                                "请按时间顺序说清这段视频：开头、中间、结尾各发生什么，"
                                "画面与字幕讲了什么。250 字以内。",
                            ),
                            timeout=18,
                        )
                        if vdesc:
                            tid = str(getattr(posts[0], "tid", "") or "")
                            caps[tid] = (
                                (caps.get(tid, "") + " " + vdesc).strip()
                            )
                            self.logger.info("[qzone] 短视频已在当前回复内读完")
            except Exception as e:  # noqa: BLE001
                self.logger.info("[qzone] 短视频前台读取跳过：%s", e)

            bg_started = False
            if any(self._post_media_obj(p_)[1] for p_ in posts):
                try:
                    if not getattr(event, "_qz_bg_started", False):
                        setattr(event, "_qz_bg_started", True)
                        asyncio.create_task(self._bg_video_followup(event, uin))
                        bg_started = True
                        self.logger.info("[qzone] 已启动后台视频解析")
                except Exception as e:  # noqa: BLE001
                    self.logger.warning("[qzone] 后台任务启动失败：%s", e)

            text = await self._render_posts(posts, uin, caps)
            if bg_started:
                # 视频还在解析：这一轮只许应一声，不许评价内容、不许说"看不到"
                text += (
                    "\n\n[注意] 视频还在读，结果没出来。"
                    "这一轮只准回一句「我去看看」，不要多写一个字，"
                    "不要提说说文字，不要评价内容，不要说看不到，也不要猜。"
                )
            return text
        except Exception as e:  # noqa: BLE001
            try:
                self.logger.warning("[qzone] 走 qzone 插件取详情失败：%s", e)
            except Exception:  # noqa: BLE001
                pass
            return None

    async def _captions(self, posts):
        """对带图/带视频的说说做识别，最多前 MAX_CAPTION_POSTS 条。"""
        result = {}
        try:
            prov = self.context.get_provider_by_id("dashscope/qwen3-vl-plus")
        except Exception:  # noqa: BLE001
            prov = None
        if prov is None:
            return result
        for p in posts:
            if len(result) >= MAX_CAPTION_POSTS:
                break
            imgs, vids = self._post_media(p)
            if not imgs and not vids:
                continue
            parts = []
            if imgs:
                d = await self._mosaic_desc(imgs)
                if d:
                    parts.append(d)
            if vids:
                d = await self._video_desc(vids[0])
                if d:
                    parts.append(d)
                else:
                    parts.append("（带视频，但画面没读出来）")
            if parts:
                result[p.get("tid")] = " ".join(parts)
        return result

    def _render(self, data, uin, captions=None):
        posts = data.get("msglist") or []
        total = data.get("total")
        if not posts:
            return f"QQ {uin} 的空间里没有可读取的公开说说。"

        captions = captions or {}
        head = total if total is not None else len(posts)
        lines = [NOTE.strip(), f"他共有 {head} 条说说，最近 {len(posts)} 条（资料，不必复述编号与时间）："]
        for i, p in enumerate(posts, 1):
            text = (p.get("content") or "").strip().replace("\n", " ")
            if len(text) > SNIPPET:
                text = text[:SNIPPET] + "…"
            imgs, vids = self._post_media(p)
            cap = captions.get(p.get("tid"))
            if text and cap:
                body = f"{text}（配图/视频内容：{cap}）"
            elif text:
                body = text
            elif cap:
                body = f"（图片内容：{cap}）"
            elif imgs:
                body = f"（无文字，{len(imgs)}张图但读不到图片）"
            else:
                body = "（这条只有日期，接口没返回正文和图片）"
            lines.append(f"{i}. [{self._fmt_ts(p.get('time'))}] {body}")
        return "\n".join(lines)

    async def _fetch(self, event, uin, num=10):
        key = (uin, num)
        hit = self._cache.get(key)
        now = time.time()
        if hit and now - hit[0] < CACHE_TTL:
            return hit[1]
        # 优先：qzone 插件（带 cookie 的详情接口，认视频/配图，能看昨天以前的）
        via = await self._fetch_via_qzone_plugin(event, uin, num)
        if via:
            self._cache[key] = (now, via)
            return via

        data, err = await self._call(event, uin, num)
        if err:
            text = err
        else:
            # 识图总预算 20 秒：超时就只给文字，绝不拖住整条回复
            try:
                caps = await asyncio.wait_for(
                    self._captions(data.get("msglist") or []), timeout=20
                )
            except asyncio.TimeoutError:
                try:
                    self.logger.warning("[qzone] 识图超 20 秒，本条只给文字")
                except Exception:  # noqa: BLE001
                    pass
                caps = {}
            text = self._render(data, uin, caps)
        self._cache[key] = (now, text)
        return text

    # ---------- 自动注入 ----------

    @filter.on_llm_request()
    async def auto_inject_qzone(self, event: AstrMessageEvent, req: ProviderRequest):
        text = event.message_str or ""
        # 关键词，或口语化的"我（之前/刚…）发的"
        if not any(k in text for k in KEYWORDS) and not re.search(
            r"我(?:之前|刚才|刚刚|刚|昨天|前天|上次|上周|早些时候)?发(?:的|了)",
            text,
        ):
            return
        # 他在问"为什么没配图/怎么没图"这类关于回复本身的问题 → 不要去翻空间
        if re.search(r"(没配图|没有配图|怎么没|为什么没|咋没|没图|图呢|图片呢)", text):
            return
        # 只在"真的在问空间内容/要去看/要评论"时才拉数据（光提一句"空间"不值得等 20 秒）
        # 动作词覆盖口语：看/瞧/翻/查/评/读/解释/啥意思/讲的什么/留个话/回一句…
        if not re.search(
            r"(看|瞧|瞅|翻|查|评|读|解释|说说看|讲讲|"
            r"什么意思|啥意思|讲的什么|讲什么|讲啥|写的什么|写的啥|说的什么|说的是啥|"
            r"发的什么|发的啥|发的是什么|拍的是|拍的啥|什么内容|啥内容|怎么样|好看吗|好看不|"
            r"在哪(?:儿)?拍的|谁拍的|长什么样|什么样子|啥样|如何|" 
            r"留个?话|回(?:他|她|一句|个话|一下)|怎么回|回复一下|说一句|"
            r"有(?:人)?评|评了|评论了|底下有|下面有)",
            text,
        ):
            return
        # 发布意图：用户是想「发/发布/写一条」新说说，而不是查看已有动态。
        # 此时不该注入“必须基于已有数据回答”的查看指令，否则会把“发”带偏成“读”，
        # 让模型卡住不回复。发布交给 astrbot_plugin_qzone 的发布工具处理。
        if re.search(r"(发|发布|写|po|PO)(一条|条|个|下|篇)?\s*(说说|动态|空间)", text):
            return
        uin = self._pick_target(event, text)
        if not uin:
            return
        # 不在这里阻塞取数据（原来要等识图 20 秒）。
        # 只提示模型：先应一句，再调工具去取，取到再说结果。
        req.system_prompt = (req.system_prompt or "") + (
            f"\n\n[系统提示] 他想看 QQ {uin} 的空间内容。"
            "请先用一句很短的话应一声（例如「我去瞧瞧」），"
            "然后调用工具 get_qzone_posts 去取；取到再据实回答，取不到就说看不到。"
            "不要凭空猜空间里有什么。"
            "拿到资料后只用自己的口吻讲看到的内容，不要复述条目、不要提读取/接口/配图数量。\n"
        )
        try:
            setattr(event, "_qz_ack_hinted", True)
            self.logger.info("[qzone] 已提示先应一句再取 QQ %s 的空间", uin)
        except Exception:
            pass

    # ---------- 工具 ----------

    @filter.llm_tool(name="get_qzone_posts")
    async def get_qzone_posts(
        self, event: AstrMessageEvent, target_qq: str = "", count: int = 10
    ):
        """读取某个 QQ 号的 QQ 空间说说（动态）内容。

        需要查看某人空间/说说/动态的原始数据时调用。
        返回的是"内部资料"：你看了之后要用自己的口吻说，不要原样复述、不要列条目、
        不要说"读取到/接口返回/配图N张/视频1段"这类话；看不清就说看不清。

        Args:
            target_qq(string): 目标 QQ 号；留空表示当前对话对话发送者本人
            count(number): 读取条数，默认 10，最多 20
        """
        # 先立刻应一句，不让他干等（只在本轮第一次调用时发）
        try:
            if not getattr(event, "_qzview_acked", False) and not getattr(
                event, "_qz_ack_hinted", False
            ):
                setattr(event, "_qzview_acked", True)
                await event.send(MessageChain().message("我去瞧瞧，稍等。"))
        except Exception:  # noqa: BLE001
            pass

        raw = str(target_qq or "").strip()
        uin = int(raw) if raw.isdigit() else int(event.get_sender_id())
        try:
            # 至少读 8 条：否则"昨天那条"常在最近 3 条之外，被当成看不到
            num = max(8, min(int(count or 10), MAX_POSTS))
        except Exception:
            num = 10
        return await self._fetch(event, uin, num)

    # ---------- 命令 ----------

    @filter.command("动态")
    async def qzone_cmd(self, event: AstrMessageEvent):
        """手动查看 QQ 空间动态：/动态 或 /动态 QQ号"""
        text = (event.message_str or "").strip()
        target = self._pick_target(event, text) if re.search(r"\d{6,12}", text) else 0
        uin = target or int(event.get_sender_id())
        yield event.plain_result(await self._fetch(event, uin, 10))
