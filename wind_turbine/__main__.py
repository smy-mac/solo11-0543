import argparse
import json
import sqlite3
from pathlib import Path

from . import audit, demo, fatigue, joint
from .exact import InputError, Rejected, encode
from .store import Store


def parser():
    root = ArgumentParser(description='离线风机演练器')
    root.add_argument('--db',required=True,help='SQLite 文件路径')
    commands = root.add_subparsers(dest='system',required=True)
    for name in ('init','demo','audit'):
        commands.add_parser(name)
    for name in ('rotor','yaw','drive','joint'):
        family = commands.add_parser(name)
        actions = family.add_subparsers(dest='action',required=True)
        show = actions.add_parser('show')
        show.add_argument('--scene',required=True)
        show.add_argument('--beat',type=int)
        if name == 'joint':
            for action in ('create','step','observe','service'):
                write = actions.add_parser(action)
                write.add_argument('--scene',required=True)
                write.add_argument('--input',required=True,type=Path)
                if action == 'step':
                    write.add_argument('--test-interrupt',action='store_true',help=argparse.SUPPRESS)
        else:
            run = actions.add_parser('run')
            run.add_argument('--fixture',required=True,type=Path)
    fatigue_cmd = commands.add_parser('fatigue', help='轴系疲劳查询与试拍办理')
    fatigue_actions = fatigue_cmd.add_subparsers(dest='action', required=True)
    fatigue_query = fatigue_actions.add_parser('query')
    fatigue_query.add_argument('--scene', required=True)
    fatigue_trial = fatigue_actions.add_parser('trial')
    fatigue_trial.add_argument('--scene', required=True)
    fatigue_trial.add_argument('--input', required=True, type=Path)
    fatigue_trial.add_argument('--cap', required=True, help='累计损伤上限（整数或精确分数）')
    fatigue_trial.add_argument('--method', choices=fatigue.METHODS, default=fatigue.DEFAULT_METHOD)
    return root


class ArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(3, encode(dict(code='INPUT_ERROR', detail=message))+'\n')


def read(path):
    def duplicates(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise InputError('duplicate JSON key')
        return obj

    def invalid(value):
        raise InputError(f'non-exact JSON number {value}')

    try:
        return json.loads(path.read_text(encoding='utf-8'),object_pairs_hook=duplicates,parse_float=invalid,parse_constant=invalid)
    except (OSError,ValueError) as exc:
        raise InputError(str(exc)) from exc


def main(argv=None):
    args = parser().parse_args(argv)
    status = 0
    try:
        with Store(args.db) as store:
            if args.system == 'init':
                store.init()
                result = dict(code='OK', schema=1)
            elif args.system == 'audit':
                result = audit.run(store)
                status = 0 if result['code']=='OK' else 4
            elif args.system == 'demo':
                store.init()
                result = demo.run(store)
                status = 0 if result['code']=='OK' else 2
            elif args.system == 'fatigue':
                if args.action == 'query':
                    with store.transaction(write=False):
                        result = fatigue.query(store, args.scene)
                else:
                    result = fatigue.trial_submit(store, args.scene, read(args.input),
                                                 args.cap, method=args.method)
                    status = 0 if result.get('accepted') else 2
            elif args.action == 'show':
                if args.beat is not None and args.beat < 1:
                    raise InputError('beat must be positive')
                with store.transaction(write=False):
                    result = joint.show(store,args.scene,None if args.system=='joint' else args.system,args.beat)
            elif args.action == 'run':
                rows = demo.bench(store,args.system,read(args.fixture))
                result = dict(code=rows[-1]['code'],results=rows)
                status = 0 if rows[-1]['accepted'] else 2
            else:
                result = joint.submit(store,args.scene,args.action,read(args.input),inject=getattr(args,'test_interrupt',False))
                status = 0 if result['accepted'] else 2
    except InputError as exc:
        result, status = dict(code='INPUT_ERROR',detail=str(exc)), 3
    except Rejected as exc:
        result, status = dict(code=str(exc)), 2
    except (sqlite3.Error,OSError,KeyError,TypeError,ValueError,AttributeError) as exc:
        result, status = dict(code='STORAGE_OR_AUDIT_ERROR',detail=str(exc)), 4
    print(encode(result))
    return status


if __name__ == '__main__':
    raise SystemExit(main())
