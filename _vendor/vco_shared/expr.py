"""Numeric parameter expressions of the design files: a number with an SI suffix, or + - * / ** over numbers and
parameter names. The function is Design Studio's (vco_studio/common.py), with the number nodes of Python 3.6 / 3.7 added; golden/expr
holds its results.

Suffixes are case sensitive: M and Meg are 1e6, m is 1e-3. A suffix is read only on a plain number, not inside an
expression. A parameter may itself be a number or an expression of numbers, not of other parameters. A plain number
that overflows (1e999) gives inf; an expression that does raises ValueError."""
import ast
import math
import operator


def evaluate_expression(expr, parameters=None):
    if isinstance(expr,(float,int)): return expr
    parameters = parameters or {}
    import re
    text=str(expr).strip()
    units={'T':1e12,'G':1e9,'M':1e6,'Meg':1e6,'K':1e3,'k':1e3,'m':1e-3,'u':1e-6,'n':1e-9,'p':1e-12,'f':1e-15}
    match=re.fullmatch(r'([-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?)(Meg|[TGMKkmunpf])?',text)
    if match: return float(match[1])*units.get(match[2],1)
    tree=ast.parse(text,mode='eval')
    ops={ast.Add:operator.add,ast.Sub:operator.sub,ast.Mult:operator.mul,ast.Div:operator.truediv,ast.Pow:operator.pow}
    def ev(n):
        if isinstance(n,ast.Constant) and isinstance(n.value,(float,int)):return n.value
        if type(n).__name__=='Num' and isinstance(n.n,(float,int)):return n.n      # Python < 3.8
        if isinstance(n,ast.Name) and n.id in parameters:return evaluate_expression(parameters[n.id],{})
        if isinstance(n,ast.UnaryOp) and isinstance(n.op,(ast.USub,ast.UAdd)):return (-1 if isinstance(n.op,ast.USub) else 1)*ev(n.operand)
        if isinstance(n,ast.BinOp) and type(n.op) in ops:
            a,b=ev(n.left),ev(n.right)
            if isinstance(n.op,ast.Pow) and abs(b)>16:raise ValueError('Exponent exceeds bounded expression domain')
            return ops[type(n.op)](a,b)
        raise ValueError('Unsupported numeric expression: '+text)
    value=ev(tree.body)
    if not math.isfinite(value): raise ValueError('Non-finite parameter')
    return value
