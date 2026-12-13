#!/usr/bin/env python3
"""批量修复 HARNESS session 中缺 id 的 user/message 事件。

背景：@deepseek-ai/dsh 0.1.0-rc.6 在持久化"第一条用户消息"（seed 后的
      steering/首条 inbox 消息物化）时漏写 message.id，导致新版校验器
      assertMessageEventShape 抛 "lacks an identified message"，整个 session
      历史加载失败（SessionPersistenceCorruptionError）。
修复：给缺 id 的 user/message 补 UUID，保持原 zstd 多 frame 结构
      （第一帧必须是恰好一行 header，逐帧独立可解压）。
用法：python3 fix_session_ids.py [sessionId...]  （不传则扫描全部）
"""
import os, sys, io, json, uuid, struct
import zstandard as zstd

ZSTD_MAGIC = 0xFD2FB528

def scan_zstd_frames(buf: bytes):
    """复刻 harness scanZstdFrames：返回 [(start,end), ...] 完整 frame 边界。"""
    frames = []
    offset = 0
    n = len(buf)
    while offset < n:
        start = offset
        if n - offset < 4:
            break
        if struct.unpack_from("<I", buf, offset)[0] != ZSTD_MAGIC:
            raise RuntimeError(f"invalid frame magic at byte {offset}")
        offset += 4
        if offset == n:
            break
        descriptor = buf[offset]
        offset += 1
        if descriptor & 24:
            raise RuntimeError(f"reserved frame-header bit at byte {offset-1}")
        content_size_flag = descriptor >> 6
        single_segment = (descriptor & 32) != 0
        checksum = (descriptor & 4) != 0
        dictionary_flag = descriptor & 3
        dictionary_bytes = 4 if dictionary_flag == 3 else dictionary_flag
        content_size_bytes = (1 if single_segment else 0) if content_size_flag == 0 else (1 << content_size_flag)
        remaining_header = (0 if single_segment else 1) + dictionary_bytes + content_size_bytes
        if n - offset < remaining_header:
            break
        offset += remaining_header
        while True:
            if n - offset < 3:
                break
            block_header = buf[offset] | (buf[offset+1] << 8) | (buf[offset+2] << 16)
            offset += 3
            last_block = (block_header & 1) != 0
            block_type = (block_header >> 1) & 3
            block_size = block_header >> 3
            if block_type == 3:
                raise RuntimeError(f"reserved block type at byte {offset-3}")
            payload_bytes = 1 if block_type == 1 else block_size
            if n - offset < payload_bytes:
                break
            offset += payload_bytes
            if last_block:
                break
        if checksum:
            if n - offset < 4:
                break
            offset += 4
        frames.append((start, offset))
    return frames


def fix_text(text: str) -> tuple[str, int]:
    """给缺 id 的 user/message 补 UUID，返回 (新文本, 修复数)。"""
    lines = text.split("\n")
    fixed = 0
    out = []
    for l in lines:
        if not l.strip():
            continue
        j = json.loads(l)
        if j.get("type") == "user/message":
            dta = j.get("data")
            if isinstance(dta, dict) and not dta.get("id"):
                dta["id"] = str(uuid.uuid4())
                j["data"] = dta
                fixed += 1
        out.append(json.dumps(j, ensure_ascii=False))
    return "\n".join(out) + "\n", fixed


def compress_frame(text_bytes: bytes) -> bytes:
    params = zstd.ZstdCompressionParameters.from_level(
        3, write_checksum=True, write_content_size=True)
    return zstd.ZstdCompressor(compression_params=params).compress(text_bytes)


def fix_session_file(path: str) -> int:
    """修复单个 session.jsonl.zstd，返回修复数。"""
    d = zstd.ZstdDecompressor()
    with open(path, "rb") as f:
        raw = f.read()

    frames = scan_zstd_frames(raw)
    if not frames:
        print(f"  {os.path.basename(os.path.dirname(path))}: 无完整 frame，跳过")
        return 0

    # 逐 frame 解压（stream_reader 兼容无 content-size 的 frame）
    frame_texts = []
    total_fixed = 0
    for (s, e) in frames:
        plain = d.stream_reader(io.BytesIO(raw[s:e])).read().decode("utf-8")
        new_plain, fx = fix_text(plain)
        total_fixed += fx
        frame_texts.append(new_plain)

    if total_fixed == 0:
        return 0

    # 备份
    bak = path + ".bak-before-idfix"
    if not os.path.exists(bak):
        with open(bak, "wb") as f:
            f.write(raw)

    # 重建：保持原 frame 分组，逐帧重压缩
    out = b"".join(compress_frame(t.encode("utf-8")) for t in frame_texts)
    with open(path, "wb") as f:
        f.write(out)
    return total_fixed


def main():
    base = "harness/home/sessions"
    targets = sys.argv[1:]
    files = []
    for dirpath, dirs, fnames in os.walk(base):
        if "session.jsonl.zstd" in fnames:
            sid = os.path.basename(dirpath)
            if not targets or sid in targets:
                files.append(os.path.join(dirpath, "session.jsonl.zstd"))

    print(f"处理 {len(files)} 个 session 文件")
    for f in sorted(files):
        sid = os.path.basename(os.path.dirname(f))
        try:
            n = fix_session_file(f)
            print(f"  {sid}: {'修复 ' + str(n) + ' 处' if n else '无需修复'}")
        except Exception as e:
            print(f"  {sid}: 处理失败: {e}")


if __name__ == "__main__":
    main()
