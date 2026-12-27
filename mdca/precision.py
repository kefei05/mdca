"""严格边界所用的有效输入十进制表示。"""
from decimal import Context, Decimal, ROUND_HALF_EVEN
from fractions import Fraction
from math import isfinite, isqrt


# 由 Machin 恒等式 16·atan(1/5)−4·atan(1/239) 核对的 π 十进制截取值。
PI_APPROX = Fraction(
    "3.14159265358979323846264338327950288419716939937510582097494459230781640628620899"
    "862803482534211706798214808651328230664709384460955058223172535940812848"
)
_ROOT_SCALE = 10**150
SQRT_THREE_APPROX = Fraction(isqrt(3 * _ROOT_SCALE**2), _ROOT_SCALE)


FLOAT_PROJECTION_UNAVAILABLE = "outside_float_range"


def finite_float_projection(value):
    """仅投影已采用的数值，溢出或非零值下溢时保留空值。"""
    try:
        projected = float(value)
    except OverflowError:
        return None
    if not isfinite(projected) or projected == 0 and value != 0:
        return None
    return projected


def shortest_fraction(value):
    """在单位换算前把已采用的有限数按 str(value) 转成有理数。"""
    if not isfinite(value):
        raise OverflowError("non_finite_numeric_input")
    return Fraction(str(value))


def angular_speed_approx(rpm):
    """以本次有效转速的十进制表示求角速度，沿用 π 的定长截取值。"""
    speed = rpm if type(rpm) is Fraction else shortest_fraction(float(rpm))
    return 2 * PI_APPROX * speed / 60


def decimal_approximation(value):
    """将有理数投影为独立于调用者环境的 50 位十进制近似证据。"""
    context = Context(prec=50, rounding=ROUND_HALF_EVEN, Emin=-999999, Emax=999999, clamp=0, traps=[])
    return str(context.divide(Decimal(value.numerator), Decimal(value.denominator)))


def thermal_feedback_gain(alpha, rws, rsa, pcu):
    """同一线性热路的反馈因子，参数可为已规范的有理数。"""
    return alpha * (rws + rsa) * pcu


def thermal_winding_numerator(ta, tref, rsa, req, pcu, stator_loss):
    """绕组不动点方程相对于铜耗基准温度的分子。"""
    return (ta - tref) + rsa * stator_loss + req * pcu


def thermal_equilibrium(*, rws, rsa, pcu, pfe, ta, tref, alpha, peddy=0, rrs=None):
    """现用被动正域中的线性固定点温度。压力扰动可传入已算出的有理数。"""
    values = (rws, rsa, pcu, pfe, ta, tref, alpha, peddy)
    numeric = (int, float, Fraction)
    if any(type(value) not in numeric for value in values) or (
            rrs is not None and type(rrs) not in numeric):
        return None

    def exact(value):
        return value if type(value) is Fraction else shortest_fraction(value)

    try:
        rws, rsa, pcu, pfe, ta, tref, alpha, peddy = map(exact, values)
        rrs = exact(rrs) if rrs is not None else None
    except OverflowError:
        return None
    if min(rws, rsa) <= 0 or min(pcu, pfe, peddy, alpha) < 0 or (rrs is not None and rrs <= 0):
        return None
    gain = thermal_feedback_gain(alpha, rws, rsa, pcu)
    if gain >= 1:
        return None
    rise = thermal_winding_numerator(ta, tref, rsa, rws + rsa, pcu, pfe + peddy) / (1 - gain)
    copper = pcu * (1 + alpha * rise)
    if copper < 0:
        return None
    rotor = None if rrs is None else ta + rsa * (copper + pfe + peddy) + rrs * peddy
    return tref + rise, rotor
