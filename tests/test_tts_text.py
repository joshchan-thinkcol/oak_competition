"""Run: .venv/bin/python -m tests.test_tts_text"""
from tts_text import Chunker, detect_language, is_goodbye, normalize, sounds_upset


def test_normalize():
    assert normalize("**HK$1,200**") == "港幣1200"
    assert normalize("保單號碼 12345678") == "保單號碼 1 2 3 4 5 6 7 8"
    assert normalize("VHIS 😀") == "自願醫保"
    assert normalize("年費500蚊") == "年費500蚊"  # short numbers stay as numbers
    assert normalize("你嘅保單號碼係PH-2026-0000-0000，啱唔啱？") == \
        "你嘅保單號碼係P H，2 0 2 6，0 0 0 0，0 0 0 0，啱唔啱？"
    assert normalize("policy 號碼 PH20260000") == "policy 號碼 P H 2 0 2 6 0 0 0 0"
    assert normalize("我哋 app 同 email 都得") == "我哋 app 同 email 都得"


def test_chunker():
    c = Chunker()
    # first piece is cut at the first comma once it has 4+ characters
    out = c.feed("物理治療可以claim，不過要有醫生轉介信，同埋要用指定診所。之後")
    assert out == ["物理治療可以claim，", "不過要有醫生轉介信，同埋要用指定診所。"], out
    assert c.flush() == ["之後"]


def test_language():
    assert detect_language("我想claim返個醫療費") == "yue"
    assert detect_language("How long does the claim take?") == "en"
    assert detect_language("我想问一下这个保险怎么赔") == "zh"
    assert detect_language("你好，我係陳先生") == "yue"


def test_goodbye():
    assert is_goodbye("好，唔該晒，拜拜。")
    assert is_goodbye("OK thank you, bye")
    assert not is_goodbye("唔該晒，不過我仲想問下保費，拜拜之前")
    assert not is_goodbye("多謝你")


def test_upset():
    assert sounds_upset("你哋真係好離譜")
    assert not sounds_upset("我想問下保費")




if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
