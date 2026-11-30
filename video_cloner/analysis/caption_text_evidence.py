"""Text-only evidence for linking an OCR observation to a spoken caption."""
from difflib import SequenceMatcher
import re


def visual_text_supports_label(observed: object, label: object) -> bool:
    def words(value):
        return re.findall(r"\w+(?:'\w+)*", str(value or "").casefold().replace("’", "'"))

    seen, target = words(observed), words(label)
    if not seen or not target:
        return False
    if any(seen[i:i+len(target)] == target for i in range(len(seen)-len(target)+1)):
        return True
    # A contraction may be associated with its spoken base token, but
    # the display spelling still belongs to the source observation.
    if len(target) == 1 and any("'" in word and word.split("'", 1)[0] == target[0] for word in seen):
        return True
    a, b = "".join(seen), "".join(target)
    if a == b:
        return True
    # A short ambiguous read is not enough to manufacture a longer label.
    # Multiword labels need substantial whole-phrase agreement.
    if min(len(a), len(b)) < 3:
        return False
    ratio = SequenceMatcher(None, a, b, autojunk=False).ratio()
    return ratio >= (0.80 if len(target) > 1 else 0.60)
