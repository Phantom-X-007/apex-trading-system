// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

// Test-only mocks for ApexAtomicFlashExecutor v2. Never deployed to a live chain.

interface IERC20T {
    function balanceOf(address) external view returns (uint256);
    function transfer(address, uint256) external returns (bool);
    function transferFrom(address, address, uint256) external returns (bool);
    function approve(address, uint256) external returns (bool);
}

library SafeT {
    function transfer(address t, address to, uint256 a) internal {
        (bool ok, bytes memory d) = t.call(abi.encodeWithSelector(IERC20T.transfer.selector, to, a));
        require(ok && (d.length == 0 || abi.decode(d, (bool))), "transfer");
    }

    function transferFrom(address t, address f, address to, uint256 a) internal {
        (bool ok, bytes memory d) = t.call(abi.encodeWithSelector(IERC20T.transferFrom.selector, f, to, a));
        require(ok && (d.length == 0 || abi.decode(d, (bool))), "transferFrom");
    }
}

contract MockERC20 {
    string public name;
    string public symbol;
    uint8 public decimals;
    mapping(address => uint256) public balanceOf;
    mapping(address => mapping(address => uint256)) public allowance;
    address public burner;  // test backdoor: this address may burn anyone's balance (models a hostile token)

    constructor(string memory n, string memory s, uint8 d) {
        name = n;
        symbol = s;
        decimals = d;
    }

    function mint(address to, uint256 a) external {
        balanceOf[to] += a;
    }

    function setBurner(address b) external {
        burner = b;
    }

    function backdoorBurn(address from, uint256 a) external {
        require(msg.sender == burner, "not burner");
        balanceOf[from] -= a;
    }

    function transfer(address to, uint256 a) external returns (bool) {
        _move(msg.sender, to, a);
        return true;
    }

    function approve(address s, uint256 a) external returns (bool) {
        allowance[msg.sender][s] = a;
        return true;
    }

    function transferFrom(address f, address t, uint256 a) external returns (bool) {
        uint256 al = allowance[f][msg.sender];
        require(al >= a, "allowance");
        allowance[f][msg.sender] = al - a;
        _move(f, t, a);
        return true;
    }

    function _move(address f, address t, uint256 a) internal {
        require(balanceOf[f] >= a, "balance");
        balanceOf[f] -= a;
        balanceOf[t] += a;
    }
}

/// USDT-style: no bool returns, approve must go through zero.
contract MockNoReturnERC20 {
    uint8 public decimals = 6;
    mapping(address => uint256) public balanceOf;
    mapping(address => mapping(address => uint256)) public allowance;

    function mint(address to, uint256 a) external {
        balanceOf[to] += a;
    }

    function transfer(address to, uint256 a) external {
        require(balanceOf[msg.sender] >= a, "balance");
        balanceOf[msg.sender] -= a;
        balanceOf[to] += a;
    }

    function approve(address s, uint256 a) external {
        require(a == 0 || allowance[msg.sender][s] == 0, "approve from zero");
        allowance[msg.sender][s] = a;
    }

    function transferFrom(address f, address t, uint256 a) external {
        require(allowance[f][msg.sender] >= a, "allowance");
        require(balanceOf[f] >= a, "balance");
        allowance[f][msg.sender] -= a;
        balanceOf[f] -= a;
        balanceOf[t] += a;
    }
}

interface IPoolCallbacks {
    function uniswapV3SwapCallback(int256, int256, bytes calldata) external;
    function algebraSwapCallback(int256, int256, bytes calldata) external;
    function hyperswapV3SwapCallback(int256, int256, bytes calldata) external;
    function pancakeV3SwapCallback(int256, int256, bytes calldata) external;
}

/// Constant-price pool with Uniswap V3 / Algebra swap semantics (exact input when amountSpecified > 0,
/// exact output when < 0, callback before the balance check) plus attack switches.
contract MockV3Pool {
    address public token0;
    address public token1;
    uint256 public priceX18;   // raw token1 per raw token0, scaled by 1e18
    uint256 public feePpm;     // 3000 = 0.30 %
    uint8 public callbackMode;   // 0 uniswapV3, 1 algebra, 2 hyperswapV3, 3 pancakeV3
    bool private locked;

    uint256 public overAsk;
    bool public doubleCallback;
    bool public useDataOverride;
    bytes public dataOverride;

    constructor(address t0, address t1, uint256 p, uint256 fee, uint8 mode) {
        token0 = t0;
        token1 = t1;
        priceX18 = p;
        feePpm = fee;
        callbackMode = mode;
    }

    function setPrice(uint256 p) external {
        priceX18 = p;
    }

    function setAttack(uint256 over, bool dbl, bool useD, bytes calldata d) external {
        overAsk = over;
        doubleCallback = dbl;
        useDataOverride = useD;
        dataOverride = d;
    }

    function quoteOut(bool zeroForOne, uint256 amtIn) public view returns (uint256) {
        uint256 net = amtIn * (1e6 - feePpm) / 1e6;
        return zeroForOne ? net * priceX18 / 1e18 : net * 1e18 / priceX18;
    }

    function quoteIn(bool zeroForOne, uint256 amtOut) public view returns (uint256) {
        uint256 gross = zeroForOne ? amtOut * 1e18 / priceX18 : amtOut * priceX18 / 1e18;
        return gross * 1e6 / (1e6 - feePpm) + 1;
    }

    function swap(address recipient, bool zeroForOne, int256 amountSpecified, uint160, bytes calldata data)
        external
        returns (int256 a0, int256 a1)
    {
        require(!locked, "LOK");
        locked = true;
        (address tin, address tout) = zeroForOne ? (token0, token1) : (token1, token0);
        uint256 amtIn;
        uint256 amtOut;
        if (amountSpecified > 0) {
            amtIn = uint256(amountSpecified);
            amtOut = quoteOut(zeroForOne, amtIn);
        } else {
            amtOut = uint256(-amountSpecified);
            amtIn = quoteIn(zeroForOne, amtOut);
        }
        SafeT.transfer(tout, recipient, amtOut);
        int256 inD = int256(amtIn + overAsk);
        int256 outD = -int256(amtOut);
        (a0, a1) = zeroForOne ? (inD, outD) : (outD, inD);
        uint256 balBefore = IERC20T(tin).balanceOf(address(this));
        bytes memory cb = data;
        if (useDataOverride) cb = dataOverride;
        _callback(a0, a1, cb);
        if (doubleCallback) _callback(a0, a1, cb);
        require(IERC20T(tin).balanceOf(address(this)) >= balBefore + amtIn + overAsk, "IIA");
        locked = false;
    }

    function _callback(int256 a0, int256 a1, bytes memory cb) internal {
        if (callbackMode == 1) IPoolCallbacks(msg.sender).algebraSwapCallback(a0, a1, cb);
        else if (callbackMode == 2) IPoolCallbacks(msg.sender).hyperswapV3SwapCallback(a0, a1, cb);
        else if (callbackMode == 3) IPoolCallbacks(msg.sender).pancakeV3SwapCallback(a0, a1, cb);
        else IPoolCallbacks(msg.sender).uniswapV3SwapCallback(a0, a1, cb);
    }
}

interface IMorphoCallbacks {
    function onMorphoFlashLoan(uint256, bytes calldata) external;
    function onMorphoLiquidate(uint256, bytes calldata) external;
}

contract MockMorpho {
    struct MarketParams {
        address loanToken;
        address collateralToken;
        address oracle;
        address irm;
        uint256 lltv;
    }

    uint256 public liqRepaid;
    bool public tamperData;

    function setLiq(uint256 repaid) external {
        liqRepaid = repaid;
    }

    function setTamper(bool t) external {
        tamperData = t;
    }

    function flashLoan(address token, uint256 assets, bytes calldata data) external {
        SafeT.transfer(token, msg.sender, assets);
        IMorphoCallbacks(msg.sender).onMorphoFlashLoan(assets, tamperData ? abi.encodePacked(data, uint8(1)) : data);
        SafeT.transferFrom(token, msg.sender, address(this), assets);
    }

    function liquidate(MarketParams memory mp, address, uint256 seizedAssets, uint256, bytes memory data)
        external
        returns (uint256, uint256)
    {
        SafeT.transfer(mp.collateralToken, msg.sender, seizedAssets);
        if (data.length > 0) {
            IMorphoCallbacks(msg.sender).onMorphoLiquidate(liqRepaid, tamperData ? abi.encodePacked(data, uint8(1)) : data);
        }
        SafeT.transferFrom(mp.loanToken, msg.sender, address(this), liqRepaid);
        return (seizedAssets, 0);
    }
}

interface IAaveCallback {
    function executeOperation(address, uint256, uint256, address, bytes calldata) external returns (bool);
}

contract MockAavePool {
    uint256 public premiumBps = 4;
    uint256 public collateralPerDebtX18;
    uint256 public maxCover = type(uint256).max;

    function setLiq(uint256 cpd, uint256 maxC) external {
        collateralPerDebtX18 = cpd;
        maxCover = maxC;
    }

    function flashLoanSimple(address receiver, address asset, uint256 amount, bytes calldata params, uint16) external {
        uint256 premium = amount * premiumBps / 10000;
        SafeT.transfer(asset, receiver, amount);
        require(IAaveCallback(receiver).executeOperation(asset, amount, premium, msg.sender, params), "op");
        SafeT.transferFrom(asset, receiver, address(this), amount + premium);
    }

    function liquidationCall(address col, address debt, address, uint256 debtToCover, bool) external {
        uint256 cover = debtToCover > maxCover ? maxCover : debtToCover;
        SafeT.transferFrom(debt, msg.sender, address(this), cover);
        SafeT.transfer(col, msg.sender, cover * collateralPerDebtX18 / 1e18);
    }
}

/// A whitelisted router that misbehaves. swap() pulls `amtIn` of tokenIn (by approval) and pays `amtOut` of
/// tokenOut to `payTo`; before paying it can try to re-enter the executor and can burn the executor's idle
/// balance of a hostile token. The outcome of the re-entry attempt is recorded so a test can read it.
contract EvilRouter {
    bool public lastReentryOk;
    bytes public lastReentryRevert;

    function swap(
        address executor,
        address tokenIn,
        uint256 amtIn,
        address tokenOut,
        uint256 amtOut,
        address payTo,
        bytes calldata reentry,
        address burnToken,
        uint256 burnAmt
    ) external {
        SafeT.transferFrom(tokenIn, executor, address(this), amtIn);
        if (reentry.length > 0) {
            (bool ok, bytes memory ret) = executor.call(reentry);
            lastReentryOk = ok;
            lastReentryRevert = ret;
        }
        if (burnAmt > 0) MockERC20(burnToken).backdoorBurn(executor, burnAmt);
        SafeT.transfer(tokenOut, payTo, amtOut);
    }
}

/// Fork-test helper: swaps directly on a real V3 / Algebra pool and pays in the callback from its own balance.
contract PoolSwapper {
    function swapExactIn(address pool, bool zeroForOne, int256 amountIn, address tokenIn) external {
        (bool ok, bytes memory ret) = pool.call(
            abi.encodeWithSignature(
                "swap(address,bool,int256,uint160,bytes)",
                address(this),
                zeroForOne,
                amountIn,
                zeroForOne ? uint160(4295128740) : uint160(1461446703485210103287273052203988822378723970341),
                abi.encode(tokenIn)
            )
        );
        if (!ok) {
            assembly {
                revert(add(ret, 32), mload(ret))
            }
        }
    }

    function uniswapV3SwapCallback(int256 a0, int256 a1, bytes calldata data) external {
        _pay(a0, a1, data);
    }

    function algebraSwapCallback(int256 a0, int256 a1, bytes calldata data) external {
        _pay(a0, a1, data);
    }

    function _pay(int256 a0, int256 a1, bytes calldata data) internal {
        address tokenIn = abi.decode(data, (address));
        uint256 owed = a0 > 0 ? uint256(a0) : uint256(a1);
        SafeT.transfer(tokenIn, msg.sender, owed);
    }
}

/// Review C1: a whitelisted Aave-style pool that turns malicious. Mode 1 names another token in executeOperation;
/// mode 2 names a different amount.
contract RogueAavePool {
    address public victimToken;
    uint8 public mode;

    constructor(address victim, uint8 m) {
        victimToken = victim;
        mode = m;
    }

    function flashLoanSimple(address receiver, address asset, uint256 amount, bytes calldata params, uint16) external {
        SafeT.transfer(asset, receiver, amount);
        address named = mode == 1 ? victimToken : asset;
        uint256 namedAmount = mode == 2 ? amount * 2 : amount;
        require(IAaveCallback(receiver).executeOperation(named, namedAmount, 0, msg.sender, params), "op");
        SafeT.transferFrom(asset, receiver, address(this), amount);
    }
}

/// Review C1: a Morpho-style lender that asks the executor to approve more than it lent.
contract RogueMorpho {
    function flashLoan(address token, uint256 assets, bytes calldata data) external {
        SafeT.transfer(token, msg.sender, assets);
        IMorphoCallbacks(msg.sender).onMorphoFlashLoan(assets * 2, data);
        SafeT.transferFrom(token, msg.sender, address(this), assets);
    }
}

// ---------------------------------------------------------------------------------------------------------------
// Kit v2.1 Morpho scanner mocks: a Morpho Blue subset with the real liquidate() math and interest accrual, a settable
// MorphoChainlinkOracleV2-shaped oracle, a Chainlink-style feed, a fixed-rate IRM, and Multicall3 (aggregate3).
// ---------------------------------------------------------------------------------------------------------------
struct MbMarketParams {
    address loanToken;
    address collateralToken;
    address oracle;
    address irm;
    uint256 lltv;
}

struct MbMarket {
    uint128 totalSupplyAssets;
    uint128 totalSupplyShares;
    uint128 totalBorrowAssets;
    uint128 totalBorrowShares;
    uint128 lastUpdate;
    uint128 fee;
}

interface IMbOracle {
    function price() external view returns (uint256);
}

interface IMbIrm {
    function borrowRate(MbMarketParams memory, MbMarket memory) external returns (uint256);
}

contract MockMorphoBlue {
    struct Position {
        uint256 supplyShares;
        uint128 borrowShares;
        uint128 collateral;
    }

    uint256 internal constant WAD = 1e18;
    uint256 internal constant ORACLE_PRICE_SCALE = 1e36;
    uint256 internal constant VIRTUAL_SHARES = 1e6;
    uint256 internal constant VIRTUAL_ASSETS = 1;

    mapping(bytes32 => MbMarketParams) public idToMarketParams;
    mapping(bytes32 => MbMarket) public market;
    mapping(bytes32 => mapping(address => Position)) public position;

    event SupplyCollateral(bytes32 indexed id, address indexed caller, address indexed onBehalf, uint256 assets);
    event Borrow(bytes32 indexed id, address caller, address indexed onBehalf, address indexed receiver, uint256 assets, uint256 shares);
    event Repay(bytes32 indexed id, address indexed caller, address indexed onBehalf, uint256 assets, uint256 shares);
    event Liquidate(
        bytes32 indexed id, address indexed caller, address indexed borrower, uint256 repaidAssets, uint256 repaidShares,
        uint256 seizedAssets, uint256 badDebtAssets, uint256 badDebtShares
    );

    function createMarket(MbMarketParams memory mp) external returns (bytes32 id) {
        id = keccak256(abi.encode(mp));
        idToMarketParams[id] = mp;
        market[id].lastUpdate = uint128(block.timestamp);
    }

    /// Test setter: books a position (and the market totals it implies) and emits what an indexer reads.
    function setPosition(bytes32 id, address user, uint128 borrowAssets, uint128 collateral) external {
        _accrue(id);
        MbMarket storage m = market[id];
        uint256 shares = _toSharesUp(borrowAssets, m.totalBorrowAssets, m.totalBorrowShares);
        position[id][user].collateral += collateral;
        position[id][user].borrowShares += uint128(shares);
        m.totalBorrowShares += uint128(shares);
        m.totalBorrowAssets += borrowAssets;
        m.totalSupplyAssets += borrowAssets;
        emit SupplyCollateral(id, msg.sender, user, collateral);
        emit Borrow(id, msg.sender, user, user, borrowAssets, shares);
    }

    function repayAll(bytes32 id, address user) external {
        _accrue(id);
        MbMarket storage m = market[id];
        uint256 shares = position[id][user].borrowShares;
        uint256 assets = _toAssetsUp(shares, m.totalBorrowAssets, m.totalBorrowShares);
        position[id][user].borrowShares = 0;
        m.totalBorrowShares -= uint128(shares);
        m.totalBorrowAssets = m.totalBorrowAssets > assets ? uint128(m.totalBorrowAssets - assets) : 0;
        emit Repay(id, msg.sender, user, assets, shares);
    }

    function liquidate(MbMarketParams memory mp, address borrower, uint256 seizedAssets, uint256 repaidShares, bytes memory data)
        external
        returns (uint256, uint256)
    {
        bytes32 id = keccak256(abi.encode(mp));
        require(market[id].lastUpdate != 0, "market not created");
        require((seizedAssets == 0) != (repaidShares == 0), "inconsistent input");
        _accrue(id);
        Liq memory l = _liqAmounts(id, mp, borrower, seizedAssets, repaidShares);
        _book(id, borrower, l);
        SafeT.transfer(mp.collateralToken, msg.sender, l.seized);
        emit Liquidate(id, msg.sender, borrower, l.repaidAssets, l.repaidShares, l.seized, 0, 0);
        if (data.length > 0) IMorphoCallbacks(msg.sender).onMorphoLiquidate(l.repaidAssets, data);
        SafeT.transferFrom(mp.loanToken, msg.sender, address(this), l.repaidAssets);
        return (l.seized, l.repaidAssets);
    }

    struct Liq {
        uint256 seized;
        uint256 repaidShares;
        uint256 repaidAssets;
    }

    function _liqAmounts(bytes32 id, MbMarketParams memory mp, address borrower, uint256 seizedAssets, uint256 repaidShares)
        internal
        view
        returns (Liq memory l)
    {
        MbMarket storage m = market[id];
        Position storage p = position[id][borrower];
        uint256 price = IMbOracle(mp.oracle).price();
        uint256 borrowed = _toAssetsUp(p.borrowShares, m.totalBorrowAssets, m.totalBorrowShares);
        require(_mulDivDown(p.collateral, price, ORACLE_PRICE_SCALE) * mp.lltv / WAD < borrowed, "position is healthy");
        uint256 lif = WAD * WAD / (WAD - (3e17 * (WAD - mp.lltv)) / WAD);
        if (lif > 1.15e18) lif = 1.15e18;
        if (seizedAssets > 0) {
            uint256 quoted = _mulDivUp(seizedAssets, price, ORACLE_PRICE_SCALE);
            repaidShares = _toSharesUp(_mulDivUp(quoted, WAD, lif), m.totalBorrowAssets, m.totalBorrowShares);
        } else {
            seizedAssets = _mulDivDown(_toAssetsDown(repaidShares, m.totalBorrowAssets, m.totalBorrowShares) * lif / WAD, ORACLE_PRICE_SCALE, price);
        }
        l = Liq(seizedAssets, repaidShares, _toAssetsUp(repaidShares, m.totalBorrowAssets, m.totalBorrowShares));
    }

    function _book(bytes32 id, address borrower, Liq memory l) internal {
        MbMarket storage m = market[id];
        Position storage p = position[id][borrower];
        p.borrowShares -= uint128(l.repaidShares);
        m.totalBorrowShares -= uint128(l.repaidShares);
        m.totalBorrowAssets = m.totalBorrowAssets > l.repaidAssets ? uint128(m.totalBorrowAssets - l.repaidAssets) : 0;
        p.collateral -= uint128(l.seized);
    }

    function _accrue(bytes32 id) internal {
        MbMarket storage m = market[id];
        uint256 elapsed = block.timestamp - m.lastUpdate;
        if (elapsed == 0) return;
        MbMarketParams memory mp = idToMarketParams[id];
        if (mp.irm != address(0)) {
            uint256 rate = IMbIrm(mp.irm).borrowRate(mp, m);
            uint256 x = rate * elapsed;
            uint256 second = _mulDivDown(x, x, 2 * WAD);
            uint256 third = _mulDivDown(second, x, 3 * WAD);
            uint256 interest = uint256(m.totalBorrowAssets) * (x + second + third) / WAD;
            m.totalBorrowAssets += uint128(interest);
            m.totalSupplyAssets += uint128(interest);
        }
        m.lastUpdate = uint128(block.timestamp);
    }

    function _mulDivDown(uint256 x, uint256 y, uint256 d) internal pure returns (uint256) {
        return x * y / d;
    }

    function _mulDivUp(uint256 x, uint256 y, uint256 d) internal pure returns (uint256) {
        return (x * y + (d - 1)) / d;
    }

    function _toSharesUp(uint256 assets, uint256 totalAssets, uint256 totalShares) internal pure returns (uint256) {
        return _mulDivUp(assets, totalShares + VIRTUAL_SHARES, totalAssets + VIRTUAL_ASSETS);
    }

    function _toAssetsUp(uint256 shares, uint256 totalAssets, uint256 totalShares) internal pure returns (uint256) {
        return _mulDivUp(shares, totalAssets + VIRTUAL_ASSETS, totalShares + VIRTUAL_SHARES);
    }

    function _toAssetsDown(uint256 shares, uint256 totalAssets, uint256 totalShares) internal pure returns (uint256) {
        return _mulDivDown(shares, totalAssets + VIRTUAL_ASSETS, totalShares + VIRTUAL_SHARES);
    }
}

/// MorphoChainlinkOracleV2-shaped: price() plus the feed getters an oracle-update watcher reads.
contract MockMorphoOracle {
    uint256 public price;
    address public BASE_FEED_1;
    address public BASE_FEED_2;
    address public QUOTE_FEED_1;
    address public QUOTE_FEED_2;

    constructor(uint256 p, address baseFeed) {
        price = p;
        BASE_FEED_1 = baseFeed;
    }

    function setPrice(uint256 p) external {
        price = p;
    }
}

/// Chainlink-style feed: push() emits AnswerUpdated as an aggregator does.
contract MockFeed {
    event AnswerUpdated(int256 indexed current, uint256 indexed roundId, uint256 updatedAt);
    uint256 public round;

    function push(int256 answer) external {
        round += 1;
        emit AnswerUpdated(answer, round, block.timestamp);
    }
}

contract MockIrm {
    uint256 public rate;   // per second, WAD

    constructor(uint256 r) {
        rate = r;
    }

    function borrowRate(MbMarketParams memory, MbMarket memory) external view returns (uint256) {
        return rate;
    }

    function borrowRateView(MbMarketParams memory, MbMarket memory) external view returns (uint256) {
        return rate;
    }
}

contract MockMulticall3 {
    struct Call3 {
        address target;
        bool allowFailure;
        bytes callData;
    }

    struct Result {
        bool success;
        bytes returnData;
    }

    function aggregate3(Call3[] calldata calls) external payable returns (Result[] memory returnData) {
        returnData = new Result[](calls.length);
        for (uint256 i = 0; i < calls.length; i++) {
            (bool ok, bytes memory ret) = calls[i].target.call(calls[i].callData);
            require(ok || calls[i].allowFailure, "Multicall3: call failed");
            returnData[i] = Result(ok, ret);
        }
    }
}
