from scel import SougouScelReader, SougouScelDownloader
from common import ROOT, build_dict_header, norm_pinyin, read_dict, write_dict
import os
import urllib.parse
import time
import requests
import re

workDir = os.environ.get("RIME_UPDATE_ROOT") or ROOT
dict_list = {
    "extra_net.dict.yaml": {
        "id": 4,
        "name": "网络流行新词",
        "increment": True,
        "max_len": 5,
    },
    "extra_minecraft.dict.yaml": {
        "id": 124017,
        "name": "Minecraft最全词库（更新至1.16.2）",
        "increment": True,
        "max_len": 6,
    },
    "extra_acg.dict.yaml": {
        "id": 50826,
        "name": "【东方project】",
        "increment": True,
        "append_only": True,
        "max_len": 5,
    },
}


# 从网页提取更新日期
def extract_update_date(dict_id):
    url = f"https://pinyin.sogou.com/dict/detail/index/{dict_id}"
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36"
    }
    try:
        response = requests.get(url, headers=headers)
        response.raise_for_status()
        if not response.text:
            return None

        # 正则匹配更新日期
        pattern = r"<div>更&nbsp;&nbsp;&nbsp;新：(\d{4}-\d{2}-\d{2}) (\d{2}:\d{2}:\d{2})</div>"
        match = re.search(pattern, response.text)

        if match:
            return match.group(1)
        return None
    except Exception as e:
        print(f"[Dict](Sogou) Failed to obtain the vocabulary update time: {str(e)}")
        return None


def _norm_pinyin(py_list):
    return norm_pinyin(" ".join(py_list))


def _default_header(dict_name, _id, _desc, version_date):
    return build_dict_header(dict_name, version_date)


# 转换为 Rime 词典格式的函数
def convert_to_rime(
    words,
    output_file,
    id,
    desc="",
    update_date=None,
    increment=False,
    append_only=False,
    max_len=4,
):
    dict_name = os.path.basename(output_file).replace(".dict.yaml", "")
    version_date = update_date if update_date else time.strftime("%Y-%m-%d")

    if increment:
        existing_header = []
        existing_entries = []
        if os.path.exists(output_file):
            existing_header, existing_entries = read_dict(output_file)

        entries_map = {}
        for w, py, wt in existing_entries:
            key = (w, py)
            if key not in entries_map or (
                wt is not None and (entries_map[key] is None or wt > entries_map[key])
            ):
                entries_map[key] = wt

        new_count = 0
        for word_info in words:
            word = word_info["word"]
            if re.search(r"[a-zA-Z0-9]", word):
                continue
            if not (2 <= len(word) <= max_len):
                continue
            pinyin = _norm_pinyin(word_info["pinyin"])
            if len(pinyin.split()) != len(word):
                continue
            if (word, pinyin) not in entries_map:
                entries_map[(word, pinyin)] = None
                new_count += 1

        header = (
            existing_header
            if append_only and existing_header
            else _default_header(dict_name, id, desc, version_date)
        )
        merged = [(w, py, wt) for (w, py), wt in entries_map.items()]
        write_dict(output_file, header, merged, sort=True)

        print(
            f"[Dict](Sogou) Incremental update: Added {new_count} new entries to {output_file}"
        )
    else:
        entries = []
        for word_info in words:
            word = word_info["word"]
            if re.search(r"[a-zA-Z0-9]", word):
                continue
            if not (2 <= len(word) <= max_len):
                continue
            pinyin = _norm_pinyin(word_info["pinyin"])
            if len(pinyin.split()) != len(word):
                continue
            entries.append((word, pinyin, None))

        header = _default_header(dict_name, id, desc, version_date)
        written = len(write_dict(output_file, header, entries, sort=True))

        print(
            f"[Dict](Sogou) Translation completed: {written}/{len(words)} entries saved to {output_file}"
        )


def main():
    for key in dict_list:
        info = dict_list[key]
        dict_id = info["id"]
        dict_name = info["name"]
        dict_desc = info.get("desc", "")
        dict_increment = info.get("increment", False)
        dict_append_only = info.get("append_only", False)
        dict_max_len = info.get("max_len", 4)

        print(f"[Dict](Sogou) Processing: {dict_name} (ID: {dict_id})")

        update_date = extract_update_date(dict_id)
        if update_date:
            print(f"[Dict](Sogou) Dict Update Date: {update_date}")

        url = f"https://pinyin.sogou.com/d/dict/download_cell.php?id={dict_id}&name={urllib.parse.quote(dict_name)}"
        output_path = os.path.join(workDir, "dicts", key)
        os.makedirs(os.path.dirname(output_path), exist_ok=True)

        try:
            downloader = SougouScelDownloader()
            scel_file, temp_flag = downloader.download(url)

            reader = SougouScelReader(scel_file)
            dict_info = reader.read_scel_info()
            print(f"[Dict](Sogou) Dict Name: {dict_info.get('Name')}")
            print(f"[Dict](Sogou) Count: {dict_info.get('CountWord')}")

            words = reader.read_scel()
            print(f"[Dict](Sogou) Actual Count: {len(words)}")

            convert_to_rime(
                words,
                output_path,
                dict_id,
                desc=dict_desc,
                update_date=update_date,
                increment=dict_increment,
                append_only=dict_append_only,
                max_len=dict_max_len,
            )
            print(f"[Dict](Sogou) Saved to: {output_path}")

            if temp_flag[0] and os.path.exists(temp_flag[2]):
                os.remove(temp_flag[2])

        except Exception as e:
            print(f"[Dict](Sogou) Failed to update dict {dict_name}: {str(e)}")
            continue

    print("[Dict](Sogou) All dict update completed!")


if __name__ == "__main__":
    main()
