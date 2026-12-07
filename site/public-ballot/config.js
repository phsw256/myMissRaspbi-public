/* Public ballot runtime configuration.
 *
 * Set `collectorSubmitUrl` to your deployed Cloudflare Worker submit endpoint, e.g.:
 *   "https://mymissraspbi-ballot.<your-subdomain>.workers.dev/api/submit"
 *
 * Leave empty ("") when testing purely static without a collector; the page will
 * automatically guide visitors to export or copy their ballot JSON so no vote is lost.
 */
window.BALLOT_CONFIG = {
  siteVersion: "public-ballot-v1.1",
  collectorSubmitUrl: "https://mymissraspbi-ballot-collector.phsw256.workers.dev/api/submit",
  projectRepoUrl: "https://github.com/phsw256/myMissRaspbi-public",
  contactHint: "也可导出 JSON 或复制评票文本发给作者（B 站私信 / 仓库反馈）。",
};
