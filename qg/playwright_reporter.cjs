// qg's Playwright reporter, added to a stage's reporters through PW_TEST_REPORTER: at the end
// of the run it writes every test of the suite to $QG_PLAYWRIGHT_RESULTS as
// {"tests": [{id, expected, statuses}]}, `id` being `file › title` as the list reporter prints
// it (file relative to the working directory, no project, no line), `statuses` one per attempt.
const fs = require("fs");
const path = require("path");

class QgResults {
  onBegin(config, suite) {
    this.config = config;
    this.suite = suite;
  }

  printsToStdio() {
    return false;
  }

  onEnd() {
    const out = process.env.QG_PLAYWRIGHT_RESULTS;
    if (!out) return;
    const known = this.config.tags || [];
    const tests = this.suite.allTests().map((test) => {
      const [, , , ...titles] = test.titlePath();
      const title = titles.join(" › ");
      const file = path.relative(process.cwd(), test.location.file);
      const extra = (test.tags || []).filter((tag) => !title.includes(tag) && !known.includes(tag));
      return {
        id: `${file} › ${title}${extra.length ? " " + extra.join(" ") : ""}`,
        expected: test.expectedStatus,
        statuses: test.results.map((result) => result.status),
      };
    });
    fs.writeFileSync(out, JSON.stringify({ tests }));
  }
}

module.exports = QgResults;
