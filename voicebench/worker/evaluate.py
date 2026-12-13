"""Deterministic oracle and latency statistics. No model-based judge."""
import math

def grade(expected, actual):
    errors=[]
    calls=actual.get('tools',[])
    wanted=expected.get('tools',[])
    if len(calls)!=len(wanted):errors.append(f'Expected {len(wanted)} tool calls; got {len(calls)}')
    for index,(want,got) in enumerate(zip(wanted,calls)):
        if want['name']!=got.get('name'):errors.append(f'Tool {index}: expected {want["name"]}, got {got.get("name")}')
        if want.get('arguments',{})!=got.get('arguments',{}):errors.append(f'Tool {index}: argument mismatch: expected {want.get("arguments",{})}, got {got.get("arguments",{})}')
    reply=actual.get('reply','')
    if expected.get('nonempty') and not reply.strip():errors.append('Empty reply')
    for phrase in expected.get('forbidden',[]):
        if phrase.lower() in reply.lower():errors.append(f'Forbidden reply fragment: {phrase}')
    return {'passed':not errors,'errors':errors}

def percentile(values,p):
    values=sorted(v for v in values if v is not None)
    if not values:return None
    return values[max(0,math.ceil(p*len(values))-1)]
