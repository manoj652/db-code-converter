using System.Data;
using Microsoft.Data.SqlClient;

namespace Example.Bank.Statements
{
    /// <summary>Statement queries used by the customer portal (SQL Server).</summary>
    public class StatementRepository
    {
        private const string MonthlySummary = @"SELECT CurrencyCode, SUM(Amount) AS Total, COUNT(*) AS Txns
FROM dbo.Transactions
WHERE AccountId = @AccountId AND DATEDIFF(month, ValueDate, GETDATE()) = 0
GROUP BY CurrencyCode";

        public SqlCommand Statement(SqlConnection conn, long accountId)
        {
            var cmd = new SqlCommand("EXEC dbo.usp_GetStatement @AccountId, @FromDate, @ToDate", conn);
            cmd.Parameters.AddWithValue("@AccountId", accountId);
            return cmd;
        }

        public SqlCommand Summary(SqlConnection conn, long accountId)
        {
            var cmd = new SqlCommand(MonthlySummary, conn);
            cmd.Parameters.AddWithValue("@AccountId", accountId);
            return cmd;
        }

        public SqlCommand LastLogin(SqlConnection conn, long customerId) =>
            new SqlCommand("SELECT TOP 1 LoginTs FROM dbo.CustomerLogins WHERE CustomerId = @CustomerId ORDER BY LoginTs DESC", conn);
    }
}
