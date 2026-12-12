"""liq_guard pure functions (docs/Gate-v1.0.9-防爆仓专项.md §23.2, §23.3, §23.6). Numbers come from Testnet runs."""
from __future__ import annotations

from decimal import Decimal

from app.core import liq_guard as lg

D = Decimal
MULT = D("0.0001")


def _pos(side="LONG", contracts="2000", mark="47636.74", entry="47630.356", mm=None, upl=None, liq="0",
         mode="cross", mult=MULT) -> lg.LiqPos:
    mark_d, entry_d, q = D(mark), D(entry), D(contracts) * mult
    side_sign = 1 if side == "LONG" else -1
    return lg.LiqPos(
        symbol="BTC_USDT", side=side, mode=mode, contracts=D(contracts), mult=mult, entry=entry_d, mark=mark_d,
        liq=None if liq is None else D(liq),
        mm=D(mm) if mm is not None else D("0.00475") * q * mark_d,
        upl=D(upl) if upl is not None else (mark_d - entry_d) * q * side_sign,
    )


TH = {"watch": D("0.10"), "warn": D("0.05"), "critical": D("0.03"), "flatten": D("0.015"), "target": D("0.05")}


def test_cross_liq_matches_testnet_single_position():
    # Testnet 2026-12-07: cross long 0.2 BTC, total 995.197751 -> exchange liq 42857.94
    p = _pos()
    liq = lg.cross_liq(p, lg.cross_equity(D("995.197751"), [p], p))
    assert abs(liq - D("42857.94")) < D("0.02"), liq


def test_cross_liq_short_is_above_mark():
    p = _pos(side="SHORT", contracts="4524", mark="47902.5", entry="47882.032891246685")
    liq = lg.cross_liq(p, lg.cross_equity(D("745.085229845128"), [p], p))
    assert abs(liq - D("49294.84")) < D("0.05"), liq  # Testnet exchange value


def test_room_status_semantics():
    assert lg.room_status(_pos(liq="0"))[0] == lg.FAR  # 0 = far, not unknown
    assert lg.room_status(_pos(liq=None))[0] == lg.UNKNOWN
    st, room = lg.room_status(_pos(liq="46467.33", mark="47868.8"))
    assert st == lg.OK and abs(room - D("0.02928")) < D("0.00001")
    st, room = lg.room_status(_pos(side="SHORT", liq="49221.65", mark="47848.8"))
    assert st == lg.OK and abs(room - D("0.02869")) < D("0.00001")


def test_levels():
    assert lg.level_for_room(None, TH) == "NORMAL"
    assert lg.level_for_room(D("0.11"), TH) == "NORMAL"
    assert lg.level_for_room(D("0.10"), TH) == "WATCH"
    assert lg.level_for_room(D("0.05"), TH) == "WARN"
    assert lg.level_for_room(D("0.03"), TH) == "CRITICAL"
    assert lg.level_for_room(D("0.015"), TH) == "FLATTEN"
    assert lg.level_for_room(D("0"), TH) == "FLATTEN"


def test_q_max_gives_exactly_the_target_room():
    # position with entry == mark (no unrealised pnl): sized to Q_max, the closed-form liq lands at exactly d below mark
    mark, total, r, d = D("47636.74"), D("995.197751"), D("0.00475"), D("0.05")
    for side in ("LONG", "SHORT"):
        qm = lg.q_max(side, mark, total, r, d)
        p = lg.LiqPos("BTC_USDT", side, "cross", qm / MULT, MULT, mark, mark, D("1"), r * qm * mark, D("0"))
        liq = lg.cross_liq(p, lg.cross_equity(total, [p], p))
        room = (mark - liq) / mark if side == "LONG" else (liq - mark) / mark
        assert abs(room - d) < D("0.0000001"), (side, room)


def test_q_max_is_none_without_equity():
    assert lg.q_max("LONG", D("100"), D("0"), D("0.005"), D("0.05")) is None
    assert lg.q_max("LONG", D("100"), D("-5"), D("0.005"), D("0.05")) is None


def test_plan_cut_reproduces_testnet_reduction():
    # Testnet LONG run: 5150 contracts, upl -5.65344, total 841.086 -> exchange confirmed keep 3201 / reduce 1949
    p = _pos(contracts="5150", mark="47868.8", entry="47879.777553398058", mm="117.099052", upl="-5.65344")
    equity = lg.cross_equity(D("841.086119720101"), [p], p)
    assert lg.plan_cut(p, equity, D("0.05"), D("1"), D("1"), D("0.5")) == (D("1949"), False)
    # per-step cap wins when smaller
    assert lg.plan_cut(p, equity, D("0.05"), D("1"), D("1"), D("0.2")) == (D("1030"), False)


def test_plan_cut_isolated_is_full_close():
    p = _pos(mode="isolated", contracts="629")
    assert lg.plan_cut(p, None, D("0.05"), D("1"), D("1"), D("0.5")) == (D("629"), True)


def test_plan_cut_dust_remainder_becomes_full_close():
    p = _pos(contracts="3", mark="100", entry="100", mm="1.5", upl="0")
    # per-step cap = 1 contract < min order size 2 -> cannot partially reduce, close everything
    cut, full = lg.plan_cut(p, D("10"), D("0.05"), D("1"), D("2"), D("0.5"))
    assert full and cut == D("3")
    # cap 1 >= min 1 but the remainder (2) is fine -> partial reduce
    assert lg.plan_cut(p, D("10"), D("0.05"), D("1"), D("1"), D("0.5")) == (D("1"), False)


def test_plan_cut_without_equity_uses_step_cap():
    p = _pos(contracts="1000")
    assert lg.plan_cut(p, None, D("0.05"), D("1"), D("1"), D("0.5")) == (D("500"), False)


def test_closing_a_cross_leg_never_shrinks_the_other_legs_room():
    """Testnet 2026-12-07 (close_other probe): closing ETH moved BTC room 11.6% -> 11.9% (long and short ETH)."""
    btc = _pos(contracts="473", mark="48092.8", entry="48100", mm="108", upl="-3.4", liq="42510.64")
    eth = _pos(side="SHORT", contracts="112", mark="1950", entry="1948", mm="7.9357908", upl="-0.2128", liq="2500",
               mult=D("0.01"))
    eth.symbol = "ETH_USDT"
    total = D("300")
    before = lg.simulate_remove([btc, eth, _pos(contracts="1")], total, 2)  # remove a dust leg: baseline
    after = lg.simulate_remove([btc, eth], total, 1)  # remove ETH, only BTC remains
    btc_room_with_eth = (btc.mark - lg.cross_liq(btc, lg.cross_equity(total, [btc, eth], btc))) / btc.mark
    assert after >= btc_room_with_eth, (after, btc_room_with_eth)
    assert before <= D("1")


def test_choose_target_prefers_the_position_whose_removal_helps_most():
    total = D("500")
    # A: big long close to liquidation; B: small, comfortable
    a = _pos(contracts="3000", mark="47868.8", entry="47868.8", liq="46467.33")
    b = _pos(contracts="300", mark="47868.8", entry="47868.8", liq="30000")
    b.symbol = "ETH_USDT"
    positions = [a, b]
    assert lg.choose_target(positions, total, [0, 1]) == 0
    # removing A leaves a healthy B; removing B leaves A where it was
    assert lg.simulate_remove(positions, total, 0) > lg.simulate_remove(positions, total, 1)


def test_isolated_positions_keep_the_exchange_room_after_removing_a_cross_leg():
    cross = _pos(contracts="1000")
    iso = _pos(mode="isolated", contracts="629", mark="52000", entry="50000", liq="57200", side="SHORT")
    room = lg.simulate_remove([cross, iso], D("1000"), 0)
    assert abs(room - D("0.10")) < D("0.0001")  # (57200-52000)/52000


def test_projected_isolated_liq_matches_testnet_within_fee_margin():
    # Testnet isolated BTC_USDT (testnet_open_check_probe.py): exchange liq vs closed form with r_eff = 0.475%
    r = Decimal('0.00475')
    liq = lg.projected_isolated_liq('LONG', Decimal('48152.865333333333'), Decimal(10), r)
    assert abs(liq - Decimal('43544.41')) < Decimal('0.01')
    assert liq > Decimal('43508.13')  # exchange liq is lower (farther): the estimate is on the safe side
    short = lg.projected_isolated_liq('SHORT', Decimal('48149.665'), Decimal(10), r)
    assert abs(short - Decimal('52714.24')) < Decimal('0.01')
    assert short < Decimal('52753.77')


def test_projected_room_edge_cases():
    assert lg.projected_room('LONG', Decimal(100), Decimal(1), Decimal('0.005')) == Decimal(1)  # 1x long: liq 0
    assert lg.projected_room('LONG', Decimal(100), Decimal(0), Decimal('0.005')) is None
    r20 = lg.projected_room('LONG', Decimal(100), Decimal(20), Decimal('0.005'))
    r10 = lg.projected_room('LONG', Decimal(100), Decimal(10), Decimal('0.005'))
    assert r20 < r10 < Decimal('0.1')



def test_cross_equity_subtracts_isolated_margin_in_mixed_account():
    # Testnet mixed account (testnet_mixed_margin_probe.py): BTC cross long 643 + ETH isolated 10x (margin 34.4459)
    btc = _pos(contracts='643', mark='47876.54', entry='47878.397511664076', liq='45985.05')
    eth = _pos(contracts='23', mark='1486.5', entry='1486.5', mode='isolated', liq='1343.12', upl='0')
    eth.margin = D('34.44592125')
    total = D('170.233610014958')
    liq_old = lg.cross_liq(btc, lg.cross_equity(total, [btc], btc))
    liq_new = lg.cross_liq(btc, lg.cross_equity(total, [btc], btc, [eth]))
    assert abs(liq_new - D('45985.05')) < D('5')  # exchange liq
    assert abs(liq_old - D('45985.05')) > D('400')  # ignoring the isolated margin was ~1.2% off


def test_from_exchange_reads_isolated_margin_only_for_isolated():
    raw = {'mark_price': '1486.5', 'liq_price': '1343.12', 'maintenance_margin': '1.62', 'unrealised_pnl': '0', 'margin': '34.4'}
    iso = lg.from_exchange({'symbol': 'ETH_USDT', 'side': 'LONG', 'quantity': '23', 'entry_price': '1486.5', 'pos_margin_mode': 'isolated', 'raw': raw}, D('0.01'))
    crs = lg.from_exchange({'symbol': 'ETH_USDT', 'side': 'LONG', 'quantity': '23', 'entry_price': '1486.5', 'pos_margin_mode': 'cross', 'raw': raw}, D('0.01'))
    assert iso.margin == D('34.4') and crs.margin == D('0')



def test_max_leverage_for_room_is_the_inverse_of_projected_room():
    r = D('0.005')
    for side in ('LONG', 'SHORT'):
        for need in (D('0.05'), D('0.08'), D('0.10'), D('0.2')):
            cap = lg.max_leverage_for_room(side, need, r)
            assert cap is not None and cap >= 1
            at_cap = lg.projected_room(side, D(100), cap, r)
            assert abs(at_cap - need) < D('0.0000001'), (side, need, at_cap)
            below = lg.projected_room(side, D(100), D(int(cap)), r)
            assert below >= need
    assert lg.max_leverage_for_room('LONG', D('1.5'), r) is None  # unreachable even at 1x



# --------------------------------------------------------------- maintenance-rate assumption


def _pos_with_rate(symbol: str, rate: str, mark: str = "47636.74", contracts: str = "2000") -> lg.LiqPos:
    """Position whose effective maintenance rate is exactly `rate` (mm = rate * qty * mark)."""
    mark_d, q = D(mark), D(contracts) * MULT
    return lg.LiqPos(
        symbol=symbol, side="LONG", mode="cross", contracts=D(contracts), mult=MULT,
        entry=mark_d, mark=mark_d, liq=D("40000"), mm=D(rate) * q * mark_d, upl=D("0"),
    )


def test_observed_rate_is_the_worst_effective_rate():
    positions = [_pos_with_rate("BTC_USDT", "0.00475"), _pos_with_rate("ETH_USDT", "0.0063")]
    assert lg.observed_rate(positions) == D("0.0063")
    assert lg.observed_rate([]) is None


def test_rate_assumption_ignores_fee_level_noise():
    # Testnet tier 1: r_eff 0.475% against the 0.5% assumption -> nothing to report.
    assert lg.rate_assumption_low([_pos_with_rate("BTC_USDT", "0.00475")], D("0.005")) is None
    # Tier 2 (0.525%) is 5% above the assumption -> still inside the 10% tolerance.
    assert lg.rate_assumption_low([_pos_with_rate("BTC_USDT", "0.00525")], D("0.005")) is None


def test_rate_assumption_flags_a_tier_crossing():
    # Tier 3 (0.575%) is 15% above the assumption: pre-open projected room is optimistic.
    worst = lg.rate_assumption_low([_pos_with_rate("BTC_USDT", "0.00575")], D("0.005"))
    assert worst is not None
    pos, rate = worst
    assert pos.symbol == "BTC_USDT" and rate == D("0.00575")


def test_rate_assumption_picks_the_worst_position_and_tolerates_unset_assumption():
    positions = [_pos_with_rate("BTC_USDT", "0.0056"), _pos_with_rate("ETH_USDT", "0.011")]
    worst = lg.rate_assumption_low(positions, D("0.005"))
    assert worst is not None and worst[0].symbol == "ETH_USDT"
    assert lg.rate_assumption_low(positions, None) is None
    assert lg.rate_assumption_low(positions, D("0")) is None
