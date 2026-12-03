// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

// Test-only RedStone Atom relay / Atom executor stand-in for ApexRedStoneAtomAdapter. Never deployed to a live chain.
// It models both flows the adapter supports:
//   operator path  updatePriceAndPayBid{value: bid}(priceTarget, priceData): collect the bid, push the price;
//   callback path  execute(adapter, operationData, priceTarget, priceData, expectedBid): push the price, call
//                  adapter.onAtomOperation(operationData), require payBid{value: expectedBid} arrived in that call.
// Hostile switches: re-enter the adapter during the bid call, or refund part of the bid.

interface IAtomAdapter {
    function onAtomOperation(bytes calldata operationData) external;
}

contract MockAtomRelay {
    uint256 public bidsCollected;
    uint256 public bidCount;
    address public reenterTarget;
    bytes public reenterData;
    bool public reentryAttempted;
    bool public reentrySucceeded;
    bytes public reentryRevertData;
    uint256 public refundWei;

    function setReenter(address target, bytes calldata data) external {
        reenterTarget = target;
        reenterData = data;
    }

    function setRefund(uint256 w) external {
        refundWei = w;
    }

    function updatePriceAndPayBid(address priceTarget, bytes calldata priceData) external payable {
        _collect(msg.value);
        if (priceTarget != address(0)) {
            (bool ok, ) = priceTarget.call(priceData);
            require(ok, "price push failed");
        }
    }

    function payBid(uint256 amount) external payable {
        require(msg.value == amount, "bid mismatch");
        _collect(msg.value);
    }

    function execute(address adapter, bytes calldata operationData, address priceTarget, bytes calldata priceData, uint256 expectedBid)
        external
    {
        if (priceTarget != address(0)) {
            (bool ok, ) = priceTarget.call(priceData);
            require(ok, "price push failed");
        }
        uint256 before = bidsCollected;
        IAtomAdapter(adapter).onAtomOperation(operationData);
        require(bidsCollected == before + expectedBid, "bid not paid");
    }

    function _collect(uint256 v) internal {
        bidsCollected += v;
        bidCount += 1;
        if (reenterTarget != address(0)) {
            reentryAttempted = true;
            (bool ok, bytes memory ret) = reenterTarget.call(reenterData);
            reentrySucceeded = ok;
            reentryRevertData = ret;
        }
        if (refundWei > 0) {
            bidsCollected -= refundWei;
            (bool ok2, ) = msg.sender.call{value: refundWei}("");
            require(ok2, "refund failed");
        }
    }

    receive() external payable {}
}
