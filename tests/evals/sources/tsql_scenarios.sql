-- Eval scenarios (SQL Server): constructs migconv fails closed on, which the agent must fix.
CREATE OR ALTER PROCEDURE dbo.usp_RefreshAvailable
AS
BEGIN
    UPDATE a
       SET a.AvailableBalance = a.Balance
      FROM dbo.Accounts a
      JOIN dbo.Branches b ON b.BranchCode = a.BranchCode
     WHERE a.Status = 'A';
END
GO

CREATE OR ALTER PROCEDURE dbo.usp_PurgeAuditBatch
    @Before datetime2
AS
BEGIN
    DELETE TOP (2) FROM dbo.AuditTrail WHERE ChangedAt < @Before;
END
GO
