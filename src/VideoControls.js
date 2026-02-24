export default function VideoControls() {
  return (
    <div className="card">
      <h3>Video Source</h3>
      <a href="http://localhost:5000/webcam" target="_blank">
        <button>Use Webcam</button>
      </a>
      <br /><br />
      <input type="file" accept="video/*" />
    </div>
  );
}