#!/usr/bin/env python3
"""A stand-in for `codex app-server --listen stdio://`: forks a thread, runs one turn, and on the way asks once
for approval to run a command (the fork must decline). Writes what it was asked into $FAKE_LOG."""
import json
import os
import sys

log = open(os.environ['FAKE_LOG'], 'a')


def emit(obj):
    print(json.dumps(obj), flush=True)


for line in sys.stdin:
    msg = json.loads(line)
    log.write(json.dumps(msg) + '\n')
    log.flush()
    method, params = msg.get('method'), msg.get('params') or {}
    if method == 'initialize':
        emit(dict(id=msg['id'], result=dict(userAgent='fake')))
    elif method == 'thread/fork':
        emit(dict(id=msg['id'], result=dict(thread=dict(id='forked-' + params['threadId']))))
    elif method == 'turn/start':
        emit(dict(id=msg['id'], result=dict(turn=dict(id='t1', items=[]))))
        emit(dict(id=99, method='item/commandExecution/requestApproval', params=dict(threadId=params['threadId'], command='rm -rf x')))
        reply = json.loads(sys.stdin.readline())
        log.write(json.dumps(reply) + '\n')
        log.flush()
        text = params['input'][0]['text']
        emit(dict(method='item/completed', params=dict(threadId=params['threadId'], turnId='t1',
                                                       item=dict(type='agentMessage', text='answer about: ' + text[-60:]))))
        emit(dict(method='turn/completed', params=dict(threadId=params['threadId'], turn=dict(id='t1', status='completed'))))
