"""Repair unquoted object keys without changing JSON string values."""

import json
import re


def quote_object_keys(text):
    out=[];i=0;quoted=False;escaped=False
    while i<len(text):
        char=text[i];out.append(char);i+=1
        if quoted:
            if escaped:escaped=False
            elif char=='\\':escaped=True
            elif char=='"':quoted=False
            continue
        if char=='"':quoted=True
        elif char in '{,':
            match=re.match(r'(\s*)([A-Za-z_][A-Za-z0-9_]*)(\s*):',text[i:])
            if match:
                out.append(match.group(1)+json.dumps(match.group(2))+match.group(3)+':')
                i+=match.end()
    return ''.join(out)
