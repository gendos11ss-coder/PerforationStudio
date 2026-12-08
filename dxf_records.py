# SPDX-License-Identifier: GPL-3.0-only
# Copyright (c) 2026 Gennady
def records(text):
    lines=text.splitlines()
    if len(lines)%2: raise ValueError('Нечётное число строк DXF. Возможно, файл повреждён.')
    result=[]
    for i in range(0,len(lines),2):
        try: code=int(lines[i].strip())
        except ValueError: raise ValueError(f'Неверный код DXF в строке {i+1}')
        value=lines[i+1].strip()
        if code==0: result.append([value,[]])
        elif result: result[-1][1].append((code,value))
    return result

def val(tags,code,default=None): return next((v for k,v in tags if k==code),default)
def num(tags,code,default=0): return float(val(tags,code,default))

