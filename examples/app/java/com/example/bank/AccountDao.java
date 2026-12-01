package com.example.bank;

import java.math.BigDecimal;
import java.sql.CallableStatement;
import java.sql.Connection;
import java.sql.PreparedStatement;
import java.sql.SQLException;

/** Plain JDBC data access for the core banking ledger (written against SQL Server). */
public class AccountDao {

    private final Connection conn;

    public AccountDao(Connection conn) {
        this.conn = conn;
    }

    public PreparedStatement topBalances(String currency) throws SQLException {
        PreparedStatement ps = conn.prepareStatement(
            "SELECT TOP 20 AccountNumber, ISNULL(Balance, 0) AS Balance " +
            "FROM dbo.Accounts WITH (NOLOCK) " +
            "WHERE CurrencyCode = ? AND Status = 'A' ORDER BY Balance DESC");
        ps.setString(1, currency);
        return ps;
    }

    public PreparedStatement todaysTransactions(long accountId) throws SQLException {
        PreparedStatement ps = conn.prepareStatement(
            "SELECT TxnId, Amount, BookingTs FROM dbo.Transactions " +
            "WHERE AccountId = ? AND ValueDate = CAST(GETDATE() AS date)");
        ps.setLong(1, accountId);
        return ps;
    }

    public PreparedStatement accountsByBranch(String branch) throws SQLException {
        // portable SQL: should need no change apart from names
        return conn.prepareStatement("SELECT AccountId, Balance FROM dbo.Accounts WHERE BranchCode = ?");
    }

    public void transfer(long from, long to, BigDecimal amount) throws SQLException {
        try (CallableStatement cs = conn.prepareCall("{call dbo.usp_TransferFunds(?, ?, ?, ?, ?)}")) {
            cs.setLong(1, from);
            cs.setLong(2, to);
            cs.setBigDecimal(3, amount);
            cs.setString(4, "API");
            cs.registerOutParameter(5, java.sql.Types.VARCHAR);
            cs.execute();
        }
    }
}
