// SPDX-License-Identifier: MIT
pragma solidity ^0.8.20;

interface IAaveV3Pool {
    function flashLoanSimple(
        address receiverAddress,
        address asset,
        uint256 amount,
        bytes calldata params,
        uint16 referralCode
    ) external;

    /// @notice Aave V3 Pool.liquidationCall. With `receiveAToken == address(0)`
    ///         the seized collateral's underlying asset is transferred to the
    ///         caller; otherwise aTokens are minted to `receiveAToken`.
    function liquidationCall(
        address collateralAsset,
        address debtAsset,
        address user,
        uint256 debtToCover,
        address receiveAToken
    ) external payable;

    /// @notice Aave V3 Pool.getUserAccountData (base currency: USD, 8 decimals).
    ///         healthFactor is scaled by 1e18; type(uint256).max when debt-free.
    function getUserAccountData(address user)
        external
        view
        returns (
            uint256 totalCollateralBase,
            uint256 totalDebtBase,
            uint256 availableBorrowsBase,
            uint256 currentLiquidationThreshold,
            uint256 ltv,
            uint256 healthFactor
        );
}
