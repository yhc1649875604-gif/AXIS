"""聊天、记忆和检索共用同一份已核验的本地词表。"""

from functools import lru_cache
from hashlib import sha256

DEEPSEEK_TOKENIZER_SHA256 = "8f9f37ca37fdc4f5fd36d5cf4d3b0e8392edb4e894fd10cc0d70b4957c8633cf"


@lru_cache(maxsize=1)
def deepseek_token_counter(path):
    from tokenizers import Tokenizer

    raw = path.read_bytes()
    if sha256(raw).hexdigest() != DEEPSEEK_TOKENIZER_SHA256:
        raise ValueError("DeepSeek V4 Pro 词表与已登记版本不一致")
    vocab = Tokenizer.from_str(raw.decode())
    return lambda text: len(vocab.encode(text, add_special_tokens=False).ids)
