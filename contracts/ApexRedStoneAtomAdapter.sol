// SPDX-License-Identifier: UNLICENSED
pragma solidity ^0.8.24;

/**
 * ApexRedStoneAtomAdapter: Option A of docs/design/REDSTONE_OEV_COMPETITOR_SPEC.md (section 4.5). It fronts a SECOND
 * deployment of the unchanged sealed ApexAtomicFlashExecutor bytecode (operator = treasury = this adapter; no reseal).
 *   operator path  executeAtomLiquidation: pay the bid through the allowlisted relay's price-update call, liquidate via
 *                  the executor, check the profit-token delta, sweep it to the cold treasury;
 *   callback path  onAtomOperation: an allowlisted Atom executor pushes the price and calls back; liquidate, check,
 *                  sweep, then pay the bid back to it (atomUpdateCalldata = its payBid call). The RedStone Atom
 *                  executors are shared by every solver, so operationData must carry the operator's EIP-191
 *                  signature over atomDigest(p): a rival solver cannot spend this adapter's bid float.
 * Any failure reverts the whole transaction: no price pushed, no liquidation, no bid paid.
 * Invariants: bid <= perTxBidCapWei and <= dailyBidCapWei - spentToday; float <= dailyBidCapWei; bidId single use;
 * minNetProfit > 0 here and minProfit > 0 in the executor; minNetProfit >= bid x the owner's per-token floor
 * (minProfitPerHype); profitToken = the asset the executor actually sweeps; the adapter approves nothing; funds leave
 * only to the treasury or as the bid to an allowlisted relay; pause never blocks emergencyWithdraw.
 */
interface IERC20Like {
    function balanceOf(address account) external view returns (uint256);
}

contract ApexRedStoneAtomAdapter {
    struct AtomLiqParams {
        address atomRelay;          // allowlisted Atom relay, price-feed adapter or Atom executor
        bytes atomUpdateCalldata;   // operator path: price update + bid settlement; callback path: payBid
        uint256 bidWei;             // winning OEV bid, native HYPE wei
        bytes executorCalldata;     // executeMorphoLiquidation / executeAaveLiquidation for the sealed executor
        address profitToken;        // the executor's profit asset (loan / debt token)
        uint256 minNetProfit;       // profit-token units, > 0, covers the bid plus the net floor
        uint64 deadlineBlock;
        bytes32 bidId;
    }

    bytes4 public constant SEL_AAVE_LIQ = bytes4(keccak256(
        "executeAaveLiquidation((uint8,address,address,address,address,address,uint256,uint256,(uint8,address,address,address,bool,uint160,bytes)[]))"));
    bytes4 public constant SEL_MORPHO_LIQ = bytes4(keccak256(
        "executeMorphoLiquidation(address,(address,address,address,address,uint256),address,uint256,uint256,(uint256,(uint8,address,address,address,bool,uint160,bytes)[]))"));

    address public owner;
    address public pendingOwner;
    address public operator;        // hot EOA: executeAtomLiquidation and pause only
    address public treasury;        // cold: every profit and every withdrawal
    address public executor;        // second sealed ApexAtomicFlashExecutor (operator = treasury = this)
    bool public paused;
    uint256 public perTxBidCapWei;
    uint256 public dailyBidCapWei;
    uint256 public spentDay;        // UTC day index of spentToday
    uint256 public spentToday;
    mapping(address => bool) public allowedRelay;
    mapping(bytes32 => bool) public usedBidId;
    mapping(address => uint256) public minProfitPerHype;   // raw profit-token units per 1 HYPE of bid; 0 = not allowed
    uint256 private _lock = 1;

    error Unauthorized(); error IsPaused(); error Reentrancy(); error ZeroAddress(); error ZeroMinProfit(); error TransferFailed();
    error NotContract(address target); error RelayNotAllowed(address relay); error Expired(uint256 deadlineBlock);
    error BidIdUsed(bytes32 bidId); error BidOverCap(uint256 bidWei, uint256 capWei); error FloatTooSmall(uint256 balanceWei, uint256 bidWei);
    error FloatOverCap(uint256 balanceWei, uint256 capWei); error SelectorNotAllowed(bytes4 selector);
    error InsufficientNetProfit(uint256 profit, uint256 minNetProfit); error BadSignature(); error BadCalldata();
    error ProfitTokenNotAllowed(address token); error ProfitTokenMismatch(address swept, address profitToken);
    error BidNotCovered(uint256 minNetProfit, uint256 cover);

    event AtomLiquidation(bytes32 indexed bidId, address indexed relay, uint256 bidWei, address profitToken, uint256 profit, bool callback);
    event ConfigUpdated(address operator, address treasury, address executor, uint256 perTxBidCapWei, uint256 dailyBidCapWei);
    event RelayUpdated(address indexed relay, bool allowed);
    event ProfitTokenFloorUpdated(address indexed token, uint256 minRawPerHype);
    event Paused(address indexed by, bool paused);
    event OwnershipTransferred(address indexed previousOwner, address indexed newOwner);
    event EmergencyWithdraw(address indexed token, uint256 amount);

    modifier onlyOwner() { if (msg.sender != owner) revert Unauthorized(); _; }
    modifier whenNotPaused() { if (paused) revert IsPaused(); _; }
    modifier nonReentrant() { if (_lock != 1) revert Reentrancy(); _lock = 2; _; _lock = 1; }

    constructor(address owner_, address operator_, address treasury_, uint256 perTxCap, uint256 dailyCap) {
        if (owner_ == address(0)) revert ZeroAddress();
        owner = owner_;
        _configure(operator_, treasury_, address(0), perTxCap, dailyCap);
    }

    // ---------------------------------------------------------------- governance (owner = cold key)
    function configure(address operator_, address treasury_, address executor_, uint256 perTxCap, uint256 dailyCap) external onlyOwner {
        if (executor_.code.length == 0) revert NotContract(executor_);
        _configure(operator_, treasury_, executor_, perTxCap, dailyCap);
    }

    function setAllowedRelay(address relay, bool allowed) external onlyOwner {
        if (allowed && relay.code.length == 0) revert NotContract(relay);   // an EOA "relay" would just pocket the bid
        allowedRelay[relay] = allowed;
        emit RelayUpdated(relay, allowed);
    }

    /// Allow a profit token and set the floor that a bid must be covered by (protects against a planner decimals bug
    /// or a stolen hot key spending HYPE for dust): minNetProfit >= ceil(bidWei * minRawPerHype / 1e18).
    function setProfitTokenFloor(address token, uint256 minRawPerHype) external onlyOwner {
        if (minRawPerHype != 0 && token.code.length == 0) revert NotContract(token);
        minProfitPerHype[token] = minRawPerHype;
        emit ProfitTokenFloorUpdated(token, minRawPerHype);
    }

    /// The hot operator may pause (risk reduction); only the owner unpauses.
    function setPaused(bool p) external {
        if (msg.sender != owner && (msg.sender != operator || !p)) revert Unauthorized();
        paused = p;
        emit Paused(msg.sender, p);
    }

    function transferOwnership(address newOwner) external onlyOwner { pendingOwner = newOwner; }

    function acceptOwnership() external {
        if (msg.sender != pendingOwner || msg.sender == address(0)) revert Unauthorized();
        emit OwnershipTransferred(owner, msg.sender);
        (owner, pendingOwner) = (msg.sender, address(0));
    }

    /// Native bid float; the balance never exceeds the daily bid cap.
    function fundBidFloat() external payable onlyOwner {
        if (address(this).balance > dailyBidCapWei) revert FloatOverCap(address(this).balance, dailyBidCapWei);
    }

    /// Always to the treasury (token 0 = native HYPE); never blocked by pause, so nothing can be trapped.
    function emergencyWithdraw(address token, uint256 amount) external onlyOwner nonReentrant {
        _toTreasury(token, amount);
        emit EmergencyWithdraw(token, amount);
    }

    /// Refunds / rescues only from the executor or an allowlisted relay; swept to the treasury after each operation.
    receive() external payable {
        if (msg.sender != executor && !allowedRelay[msg.sender]) revert Unauthorized();
    }

    // ---------------------------------------------------------------- execution
    function executeAtomLiquidation(AtomLiqParams calldata p) external whenNotPaused nonReentrant {
        if (msg.sender != operator) revert Unauthorized();
        _run(p, false);
    }

    /// operationData = abi.encode(AtomLiqParams, bytes operatorSig).
    function onAtomOperation(bytes calldata operationData) external whenNotPaused nonReentrant {
        (AtomLiqParams memory p, bytes memory sig) = abi.decode(operationData, (AtomLiqParams, bytes));
        if (!allowedRelay[msg.sender] || p.atomRelay != msg.sender) revert Unauthorized();
        _requireOperatorSig(atomDigest(p), sig);
        _run(p, true);
    }

    /// What the operator signs (EIP-191 personal_sign of this hash), bound to this chain and this adapter.
    function atomDigest(AtomLiqParams memory p) public view returns (bytes32) {
        return keccak256(abi.encode(block.chainid, address(this), p.atomRelay, keccak256(p.atomUpdateCalldata), p.bidWei,
            keccak256(p.executorCalldata), p.profitToken, p.minNetProfit, p.deadlineBlock, p.bidId));
    }

    function _run(AtomLiqParams memory p, bool callback) internal {
        if (!allowedRelay[p.atomRelay]) revert RelayNotAllowed(p.atomRelay);
        if (p.minNetProfit == 0) revert ZeroMinProfit();
        if (block.number > p.deadlineBlock) revert Expired(p.deadlineBlock);
        if (usedBidId[p.bidId]) revert BidIdUsed(p.bidId);
        bytes4 sel = bytes4(p.executorCalldata);
        if (p.executorCalldata.length < 4 || (sel != SEL_MORPHO_LIQ && sel != SEL_AAVE_LIQ)) revert SelectorNotAllowed(sel);
        if (executor.code.length == 0) revert NotContract(executor);
        _checkProfitToken(p, sel);
        uint256 day = block.timestamp / 1 days;
        if (day != spentDay) (spentDay, spentToday) = (day, 0);
        if (p.bidWei > perTxBidCapWei) revert BidOverCap(p.bidWei, perTxBidCapWei);
        if (spentToday + p.bidWei > dailyBidCapWei) revert BidOverCap(p.bidWei, dailyBidCapWei);
        if (address(this).balance < p.bidWei) revert FloatTooSmall(address(this).balance, p.bidWei);
        usedBidId[p.bidId] = true;
        spentToday += p.bidWei;
        uint256 nativeFloor = address(this).balance - p.bidWei;
        uint256 bal0 = IERC20Like(p.profitToken).balanceOf(address(this));

        if (!callback) _call(p.atomRelay, p.bidWei, p.atomUpdateCalldata);     // push price + pay bid
        _call(executor, 0, p.executorCalldata);                                // sealed executor: minProfit > 0 or revert
        uint256 bal1 = IERC20Like(p.profitToken).balanceOf(address(this));
        if (bal1 < bal0 + p.minNetProfit) revert InsufficientNetProfit(bal1 > bal0 ? bal1 - bal0 : 0, p.minNetProfit);
        if (callback) _call(p.atomRelay, p.bidWei, p.atomUpdateCalldata);      // payBid back to the Atom executor

        _toTreasury(p.profitToken, bal1);
        if (address(this).balance > nativeFloor) _toTreasury(address(0), address(this).balance - nativeFloor);
        emit AtomLiquidation(p.bidId, p.atomRelay, p.bidWei, p.profitToken, bal1 - bal0, callback);
    }

    // ---------------------------------------------------------------- internals
    function _checkProfitToken(AtomLiqParams memory p, bytes4 sel) internal view {
        uint256 floorRaw = minProfitPerHype[p.profitToken];
        if (floorRaw == 0) revert ProfitTokenNotAllowed(p.profitToken);
        uint256 cover = (p.bidWei * floorRaw + 1e18 - 1) / 1e18;
        if (p.minNetProfit < cover) revert BidNotCovered(p.minNetProfit, cover);
        // the asset the sealed executor sweeps: Morpho marketParams.loanToken (arg word 1) or Aave plan.debtAsset (plan word 4)
        bytes memory d = p.executorCalldata;
        uint256 pos = 36;
        if (sel == SEL_AAVE_LIQ) {
            if (d.length < 36) revert BadCalldata();
            uint256 off;
            assembly { off := mload(add(d, 36)) }
            if (off > d.length) revert BadCalldata();
            pos = 4 + off + 128;
        }
        if (d.length < pos + 32) revert BadCalldata();
        uint256 w;
        assembly { w := mload(add(add(d, 32), pos)) }
        if (w > type(uint160).max) revert BadCalldata();
        if (address(uint160(w)) != p.profitToken) revert ProfitTokenMismatch(address(uint160(w)), p.profitToken);
    }

    function _requireOperatorSig(bytes32 digest, bytes memory sig) internal view {
        if (operator == address(0) || sig.length != 65) revert BadSignature();
        bytes32 r;
        bytes32 s;
        uint8 v;
        assembly {
            r := mload(add(sig, 32))
            s := mload(add(sig, 64))
            v := byte(0, mload(add(sig, 96)))
        }
        // low-s only (EIP-2): s <= secp256k1n / 2, written in decimal so it is not mistaken for a key
        if ((v != 27 && v != 28) || uint256(s) > 57896044618658097711785492504343953926418782139537452191302581570759080747168) revert BadSignature();
        address signer = ecrecover(keccak256(abi.encodePacked("\x19Ethereum Signed Message:\n32", digest)), v, r, s);
        if (signer == address(0) || signer != operator) revert BadSignature();
    }

    function _configure(address operator_, address treasury_, address executor_, uint256 perTxCap, uint256 dailyCap) internal {
        if (treasury_ == address(0)) revert ZeroAddress();
        (operator, treasury, executor, perTxBidCapWei, dailyBidCapWei) = (operator_, treasury_, executor_, perTxCap, dailyCap);
        emit ConfigUpdated(operator_, treasury_, executor_, perTxCap, dailyCap);
    }

    function _call(address to, uint256 value, bytes memory data) internal {
        (bool ok, bytes memory ret) = to.call{value: value}(data);
        if (!ok) assembly { revert(add(ret, 32), mload(ret)) }
    }

    /// token 0 = native HYPE; ERC20 transfer tolerates tokens that return nothing.
    function _toTreasury(address token, uint256 amount) internal {
        if (amount == 0) return;
        (bool ok, bytes memory ret) = token == address(0)
            ? treasury.call{value: amount}("")
            : token.call(abi.encodeWithSelector(0xa9059cbb, treasury, amount));
        if (!ok || (token != address(0) && ret.length != 0 && !abi.decode(ret, (bool)))) revert TransferFailed();
        if (token != address(0) && ret.length == 0 && token.code.length == 0) revert NotContract(token);   // EOA "token"
    }
}
