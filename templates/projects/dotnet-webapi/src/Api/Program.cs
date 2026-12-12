var builder = WebApplication.CreateBuilder(args);
var app = builder.Build();

app.MapGet("/health", () => Results.Ok(new { status = "ok" }));

app.Run();

// Lets the test project start the API in memory (WebApplicationFactory<Program>).
public partial class Program { }
