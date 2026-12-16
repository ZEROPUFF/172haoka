"""改写知识库里的宽带话术：本项目只做流量卡，不再有宽带业务。

背景：`md-客户常见问题`（客户常见问题话术）里原本有一节「五、宽带」，
写着「有，商品库里筛"宽带"就能看到…」，顾客问宽带时 AI 会照着答。
宽带商品已从库里清理，这里把这一节改成「只做手机流量卡，没有宽带业务」，
并去掉资费章节里顺带提到的宽带安装费，随后重建该文档的分块并补向量。

用法（容器内 /app/backend 下）：
    python fix_kb_broadband.py            # 只预览改动，不写库
    python fix_kb_broadband.py --yes      # 备份数据库后写入并重建分块

只改这一篇文档，其他知识库文档、商品数据不受影响。
"""
import argparse
import re
import sqlite3
import sys
from datetime import datetime

from app import database
from app.services import chunks

DOC_ID = "md-客户常见问题"
DOC_TITLE = "客户常见问题话术"

NEW_SECTION = """## 五、宽带

### 有没有宽带套餐？怎么办宽带？装宽带？
这边只做手机流量卡，没有宽带业务。
"""

# 四、套餐与资费里顺带提到的宽带安装费，一并去掉
OLD_FEE_SENTENCE = "宽带类可能有安装费、光猫押金，这些商品页上会写明。"
NEW_FEE_SENTENCE = ""


def backup_db():
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    dst = database.DB_PATH.with_name("haoka-before-kbfix-%s.db" % ts)
    src = sqlite3.connect(str(database.DB_PATH))
    d = sqlite3.connect(str(dst))
    try:
        src.backup(d)
    finally:
        d.close()
        src.close()
    return dst


def patch_content(text):
    """返回 (新正文, 是否改动, 提示列表)。"""
    notes = []
    new = text

    # 1) 替换「五、宽带」整节（到下一个二级标题前）
    pat = re.compile(r"(?ms)^## 五、宽带\s*\r?\n.*?(?=^## [^\n]*\r?\n)")
    if pat.search(new):
        new = pat.sub(NEW_SECTION + "\n", new, count=1)
        notes.append("已替换「五、宽带」章节")
    elif "只做手机流量卡，没有宽带业务" in new:
        notes.append("「五、宽带」章节已是新口径，跳过")
    else:
        notes.append("未找到「五、宽带」章节（可能格式已变，需人工检查）")

    # 2) 去掉资费章节里的宽带安装费说明
    if OLD_FEE_SENTENCE in new:
        new = new.replace(OLD_FEE_SENTENCE, NEW_FEE_SENTENCE)
        notes.append("已删除宽带安装费说明")

    return new, new != text, notes


def find_doc(conn):
    r = conn.execute("SELECT doc_id, content FROM kb_docs WHERE doc_id=?", (DOC_ID,)).fetchone()
    if r:
        return r
    r = conn.execute("SELECT doc_id, content FROM kb_docs WHERE title LIKE ?",
                     ("%" + DOC_TITLE + "%",)).fetchone()
    if r:
        return r
    return conn.execute("SELECT doc_id, content FROM kb_docs WHERE content LIKE ?",
                        ("%商品库里筛%\u5bbd\u5e26%",)).fetchone()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--yes", action="store_true", help="确认写入（不加只预览）")
    args = ap.parse_args()

    conn = database.get_conn()
    try:
        doc = find_doc(conn)
        if not doc:
            print("没找到客户常见问题文档，无需修改", flush=True)
            return 0
        doc_id, old = doc["doc_id"], doc["content"] or ""
        new, changed, notes = patch_content(old)
        print("文档：%s（%d 字）" % (doc_id, len(old)), flush=True)
        for n in notes:
            print("  - " + n, flush=True)
        if not changed:
            print("正文无需修改", flush=True)
            return 0

        # 打印修改后仍含「宽带」的行，便于人工确认没有残留的旧话术
        left = [(i, ln.strip()) for i, ln in enumerate(new.splitlines())
                if "宽带" in ln or "单宽" in ln or "FTTR" in ln]
        print("修改后含宽带字样的行（%d 处）：" % len(left), flush=True)
        for i, ln in left:
            print("  L%d: %s" % (i + 1, ln[:110]), flush=True)
        if not args.yes:
            print("\n以上为预览，未做任何修改。确认修改请加 --yes", flush=True)
            return 0

        conn.close()
        bak = backup_db()
        print("\n已备份数据库：%s" % bak, flush=True)

        conn = database.get_conn()
        conn.execute("UPDATE kb_docs SET content=? WHERE doc_id=?", (new, doc_id))
        conn.commit()
        res = chunks.rebuild_one(doc_id, conn)
        print("重建分块：%s" % res, flush=True)
        conn.close()
        conn = None

        from app.services import embed
        if embed.enabled():
            try:
                print("补向量：%s" % embed.run(), flush=True)
            except Exception as e:
                print("补向量失败（不影响文档与分块，可稍后重跑同步补）：%s" % e, flush=True)
        else:
            print("未配置向量模型，跳过补向量", flush=True)
        print("完成", flush=True)
        return 0
    finally:
        if conn is not None:
            conn.close()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:
        print("处理失败：%s" % e, flush=True)
        sys.exit(1)
